# -*- coding: utf-8 -*-
"""队列执行引擎（纯逻辑，不依赖 PySide6）。

职责（与 automation.py 同模式：只依赖标准库 + core）：
- 队列配置 config.json["queue"]：标签、手动添加列表、全局设置 + sanitize；
- 标签模型：内置标签锁死、普通/特殊类型互斥校验、前后台归类；
- 可执行判定：按刷新周期日志（check_queue_cycles + build_execution_plan，
  v1.10.26 起）判断已完成跳过 / 未完成执行；对应不到日志项目的任务退回
  刷新点 + 上次成功/失败时间（judge_executable）兜底；支持标签筛选；
- 运行状态 cache_dir()/queue_state.json：原子写、损坏备份 .corrupt；
- 队列日志 cache_dir()/queue_logs/queue-YYYY-MM-DD.log（追加写，保留 30 天）；
- 调度器 QueueRunner 见文件后半部分。

业务判定只在本模块（纯逻辑层），UI 不复制。
"""

from __future__ import annotations

import copy
import fnmatch
import json
import math
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
from typing import Dict, List, Optional, Tuple

import automation
import core
import shortcut

# ==================== 常量 / 默认值 ====================

KIND_NORMAL = "normal"        # 后台类：可并发
KIND_SPECIAL = "special"      # 前台类：逐个运行（可与 1 个后台配对）
KIND_EXCLUSIVE = "exclusive"  # 单独运行：独占，运行时不允许任何其他任务
TAG_KINDS = (KIND_NORMAL, KIND_SPECIAL, KIND_EXCLUSIVE)

SCHED_BG = "bg"
SCHED_FG = "fg"
SCHED_SOLO = "solo"

# v1.10.50：龙息神迹任务检测到 WeGame 登录窗口持续出现的时间阈值；
# 持续超过该秒数判定需要重新登录，直接结束任务并标记失败、不自动重跑。
WEGAME_LOGIN_CONFIRM_SEC = 20.0

# ==================== 智能看护常量（v1.10.53） ====================

# 失败输出早判：任务 stdout 尾部命中这些标记时说明机器人已明确失败，但进程常常
# 挂起不退出（实测崩坏三「任务流程失败」、雷索纳斯 SSL 警告刷屏、MFAA 停止前状态
# FAILED/NOT_STARTED）。命中后等 fail_detect_grace_sec 秒，进程仍不退就提前结束，
# 不再干等超时。
FAIL_OUTPUT_STRONG = (
    r"任务流程失败",
    r"停止前状态\s*[：:]\s*(?:FAILED|NOT_STARTED)",
    r"Tasker\.Task\.Failed",
)
# 软信号：单条警告本身不一定判死（可能是可恢复的网络抖动），但持续刷屏说明卡住，
# 等待宽限期后仍未退出才提前结束；不覆盖进程自然退出的返回码判定。
# v1.10.57：移除「代理设置的SSL验证错误」——实测 MFAAvalonia 全系列实例启动后
# 固定触发约 10 行 .NET 未观察任务异常（后台网络检查），任务本身仍正常执行；
# 旧版把它当软失败信号会误杀前台任务。真正的卡死由双通道静默看门狗兜底。
FAIL_OUTPUT_SOFT = ()
_FAIL_STRONG_RE = re.compile("|".join(FAIL_OUTPUT_STRONG))
_FAIL_SOFT_RE = re.compile("|".join(FAIL_OUTPUT_SOFT) or r"(?!)")

# 日志静默看门狗：N 分钟（v1.10.56 默认 3）无新日志判卡死；到一半时先 WARN。
# 同时监控 DC 捕获的输出流与任务自身自动化日志（两者都静默才判），
# 各自在启动后确实产出过内容时才启用（纯 GUI 无输出的程序不误杀）。
SILENCE_WARN_RATIO = 0.5
# v1.10.56：归一化后连续 N 行完全相同（去时间戳/进程号/数字）判重试循环失败
DEFAULT_REPEAT_LINE_LIMIT = 50
REPEAT_NORM_MAX = 220
# v1.10.57：重复行必须同时满足最小持续时长，避免 MuMuPlayerExtras 等
# 高频轮询在数秒内刷出 50 行被误判卡死（实测 3.6 秒 101 行）。
DEFAULT_REPEAT_MIN_SEC = 180.0
POLL_REPEAT_LINE_LIMIT = 500
REPEAT_POLL_PATTERNS = (
    r"MuMuPlayerExtras::get_display_id",
    r"\[display_id=#?\]",
)
_REPEAT_POLL_RE = re.compile("|".join(REPEAT_POLL_PATTERNS), re.I)
AUTO_LOG_SCAN_INTERVAL = 2.0
# 自适应超时：按最近成功耗时 2×P90 估算，下限 20 分钟、上限为默认/手动超时
ADAPTIVE_MIN_SAMPLES = 3
ADAPTIVE_FLOOR_MIN = 20.0
DURATION_HISTORY_MAX = 20
# 失败现场取证：截屏 + 窗口 + ACE 状态，保留同队列日志（7 天）
FAILSHOT_KEEP_DAYS = 7
# 切前台守卫失败态日志节流（秒）：首次立即记，此后同状态每 5 分钟记一次
FG_FAIL_LOG_INTERVAL = 300.0
# 会话锁定检测节流（秒）
SESSION_CHECK_INTERVAL = 10.0
# v1.10.54：调度主循环连续异常熔断阈值（单拍异常隔离后仍连续失败 → 中止本轮）
MAIN_LOOP_ERROR_LIMIT = 20


def _is_dragonheir_entry(entry: dict) -> bool:
    """任务是否对应龙息神迹（名称/程序/路径/游戏进程任一命中）。"""
    e = entry or {}
    txt = " ".join(str(e.get(k) or "") for k in
                   ("name", "program", "path", "game_process")).lower()
    return ("龙息" in txt) or ("dragonheir" in txt)

ITEM_TYPES = ("exe", "bat", "py")

BUILTIN_TAG_IDS = ("tag_foreground", "tag_background", "tag_solo")
DEFAULT_TAGS = [
    {"id": "tag_foreground", "name": "前台标签", "kind": KIND_SPECIAL, "builtin": True},
    {"id": "tag_background", "name": "后台标签", "kind": KIND_NORMAL, "builtin": True},
    {"id": "tag_solo", "name": "单独运行", "kind": KIND_EXCLUSIVE, "builtin": True},
]
DEFAULT_FOREGROUND_TAG = "tag_foreground"
DEFAULT_SOLO_TAG = "tag_solo"

DEFAULT_SETTINGS = {
    "default_refresh_time": "04:00",
    "default_timeout_min": 30,
    "bg_delay_sec": 3,
    "bg_ready_timeout_sec": 60,
    "max_retries": 1,
    "retry_delay_sec": 30,
    "concurrency": 2,
    "show_completed": False,
    # v1.10.19 任务结束判定：script_closed=脚本进程退出 /
    # game_closed=游戏退出 / game_or_script_closed=游戏或脚本进程退出
    "finish_mode": "script_closed",
    # v1.10.24 手动执行队列结束后自动退出 DailyChecker
    "quit_after_run": True,
    # v1.10.25 每轮结束后自动检查日志；检查未完成且本轮执行过的任务自动重跑
    #（v1.10.26 起按周期计，每任务每周期最多 1 次）
    "auto_rerun": True,
    # v1.10.26 队列结束时触发一次日常检查（即使不自动重跑，也刷新检查结果/历史）
    "final_check": True,
    # v1.10.31 队列结束后的日常检查是否发送日常检查通知（默认关闭，避免与自动化汇总重复）
    "final_check_notify": False,
    # v1.10.45 任务最终失败时 Windows 托盘弹窗提醒（远程推送不受影响）
    "win_notify_failed": True,
    # v1.10.51 龙息神迹检测到 WeGame 需要重新登录时推送提醒（钉钉 + 托盘气泡）
    "wegame_login_notify": True,
    # v1.10.55 调度主循环熔断/队列异常中止时推送提醒（钉钉 + 托盘气泡）
    "abort_notify": True,
    # v1.10.46 每天固定时刻自动执行一轮队列（HH:MM，空 = 关闭）；last = 上次触发日期闸门
    "queue_auto_time": "",
    "queue_auto_last": "",
    # v1.10.26 定时强制暂停规则：[{"time": "HH:MM", "action": "stop|exit|reboot|shutdown|sleep"}]
    "force_pause_rules": [],
    # 定时强制暂停后，执行电源动作前的倒计时秒数（可取消）
    "force_pause_delay_sec": 30,
    # v1.10.53 智能看护：按历史耗时自适应超时 / 输出静默看门狗 / 失败输出早判 /
    # 失败与超时现场取证 / 任务结束与前台启动前的 ACE 反作弊残留清理
    "adaptive_timeout": True,
    "silence_timeout_min": 3,
    "repeat_line_limit": DEFAULT_REPEAT_LINE_LIMIT,
    "fail_detect": True,
    "fail_detect_grace_sec": 30,
    "failshot": True,
    "ace_cleanup": True,
}
PAUSE_ACTIONS = (
    ("stop", "仅停止队列"),
    ("exit", "退出程序"),
    ("reboot", "重启电脑"),
    ("shutdown", "关机"),
    ("sleep", "睡眠"),
)
PAUSE_ACTION_TEXT = dict(PAUSE_ACTIONS)
PAUSE_RULES_MAX = 30
FINISH_MODES = ("script_closed", "game_closed", "game_or_script_closed")
FINISH_MODE_TEXT = {"script_closed": "脚本进程退出",
                    "game_closed": "游戏退出",
                    "game_or_script_closed": "游戏或脚本进程退出"}
# 结束判定常量（与 automation.py 同值）
SCRIPT_CONFIRM_SECONDS = 0.3      # 脚本至少存活过该秒数才算真的跑起来过
STARTUP_FAIL_SECONDS = 1.5        # 存活不足该秒且返回码非 0、无残留 → 启动失败
GAME_DWELL_SECONDS = 5.0          # 游戏/脚本关闭判定：至少运行过该秒数后才认已关闭
KILL_WAIT_SECONDS = 2.5           # 强杀脚本进程树后等待其从系统进程表消失的上限（v1.10.24）

STATE_VERSION = 1
TIME_FMT = "%Y-%m-%d %H:%M:%S"
LOG_KEEP_DAYS = 7            # 队列日志保留天数（最多保留 7 天）


def _new_id(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:8]


def default_queue_cfg() -> dict:
    return {
        "tags": copy.deepcopy(DEFAULT_TAGS),
        "items": [],
        "settings": copy.deepcopy(DEFAULT_SETTINGS),
    }


# ==================== 时间工具 ====================

def parse_hhmm(text) -> Optional[Tuple[int, int]]:
    """解析 "HH:MM"（24 小时制），非法返回 None。兼容全角冒号（v1.10.46）。"""
    try:
        parts = str(text or "").strip().replace("：", ":").split(":")
        if len(parts) != 2:
            return None
        hh, mm = int(parts[0]), int(parts[1])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return None
        return hh, mm
    except (TypeError, ValueError):
        return None


def norm_hhmm(text) -> Optional[str]:
    """规范为 "HH:MM"；非法返回 None。空串返回 ""。"""
    if text is None or str(text).strip() == "":
        return ""
    hm = parse_hhmm(text)
    if hm is None:
        return None
    return "%02d:%02d" % hm


def format_time(ts: Optional[float]) -> str:
    if not ts:
        return ""
    return time.strftime(TIME_FMT, time.localtime(ts))


def parse_time(text) -> Optional[float]:
    """本地时间字符串 → epoch 秒；空/非法返回 None。"""
    s = str(text or "").strip()
    if not s:
        return None
    for fmt in (TIME_FMT, "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return time.mktime(time.strptime(s, fmt))
        except ValueError:
            continue
    return None


def latest_refresh_point(now: float, hhmm: str) -> float:
    """最近一次已经过去的刷新点（今天 hh:mm；若还没到 → 昨天 hh:mm）。"""
    hm = parse_hhmm(hhmm) or parse_hhmm(DEFAULT_SETTINGS["default_refresh_time"])
    lt = time.localtime(now)
    cand = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hm[0], hm[1], 0, 0, 0, -1))
    if cand > now:
        # v1.10.29：用 mktime 的「日期 -1」归一化算昨天，不用 -86400（夏令时地区差一小时）
        cand = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - 1,
                            hm[0], hm[1], 0, 0, 0, -1))
    return cand


def next_refresh_point(now: float, hhmm: str) -> float:
    """下一次尚未到达的刷新点（今天 hh:mm 还没到 → 今天；已过/正好 → 明天）。

    v1.10.25：队列无可执行任务时据此判断「是否还有任务在等刷新点到点」。
    """
    hm = parse_hhmm(hhmm) or parse_hhmm(DEFAULT_SETTINGS["default_refresh_time"])
    lt = time.localtime(now)
    cand = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hm[0], hm[1], 0, 0, 0, -1))
    if cand > now:
        return cand
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + 1, hm[0], hm[1], 0, 0, 0, -1))


def cycle_key(now: float, hhmm: str) -> str:
    """当前日常周期的唯一键：最近一次刷新点的本地时间字符串（v1.10.26）。

    自动重跑「每任务每周期最多 1 次」按周期键记录，跨午夜 / 刷新点变化时
    自然进入新周期，不再按自然日一刀切。
    """
    rp = latest_refresh_point(now, hhmm)
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(rp))


def due_pause_rules(settings: dict, now: Optional[float] = None,
                    fired_keys=None) -> List[dict]:
    """返回当前分钟到点、尚未触发过的定时强制暂停规则（v1.10.26）。"""
    now = time.time() if now is None else now
    cur = time.strftime("%H:%M", time.localtime(now))
    fired = set(fired_keys or ())
    out: List[dict] = []
    for r in (settings or {}).get("force_pause_rules") or []:
        if not isinstance(r, dict):
            continue
        if str(r.get("time") or "") != cur:
            continue
        if str(r.get("action") or "") not in PAUSE_ACTION_TEXT:
            continue
        if pause_fire_key(now, r) in fired:
            continue
        out.append(dict(r))
    return out


def pause_fire_key(now: float, rule: dict) -> str:
    """某条暂停规则在今天的唯一键（用于当天只触发一次）。"""
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    return "%s|%s|%s" % (day, rule.get("time") or "", rule.get("action") or "")


def next_force_pause_ts(settings: dict, now: Optional[float] = None) -> Optional[float]:
    """下一次定时强制暂停的时间戳（今天尚未到点，已过则按明天）；无有效规则返回 None。

    v1.10.33：刷新点晚于这个时刻的任务等不到（到点队列就被暂停/重启），
    不进入等待列表，按「前一天周期」在下一轮队列执行。
    """
    now = time.time() if now is None else float(now)
    lt = time.localtime(now)
    best: Optional[float] = None
    for r in (settings or {}).get("force_pause_rules") or []:
        if not isinstance(r, dict):
            continue
        if str(r.get("action") or "") not in PAUSE_ACTION_TEXT:
            continue
        t = str(r.get("time") or "").strip()
        if len(t) != 5 or t[2] != ":":
            continue
        try:
            hh, mm = int(t[:2]), int(t[3:])
        except ValueError:
            continue
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            continue
        ts = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
        if ts <= now:
            # 用日历「次日」而非 +86400：跨夏令时切换日后者会偏移 1 小时
            try:
                ts = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + 1, hh, mm, 0, 0, 0, -1))
            except (OverflowError, ValueError):
                ts += 86400
        if best is None or ts < best:
            best = ts
    return best


# ==================== 配置清洗 ====================

def _infer_item_type(path: str) -> str:
    low = str(path or "").lower()
    if low.endswith((".py", ".pyw")):
        return "py"
    if low.endswith((".bat", ".cmd")):
        return "bat"
    return "exe"


def _to_number(v, default=0):
    try:
        if isinstance(v, bool):
            return default
        n = float(v)
        # v1.10.29：拒绝 NaN / inf（json 默认接受 Infinity，int(inf) 会抛 OverflowError 把
        # sanitize_queue / 配置加载打崩溃）
        if not math.isfinite(n):
            return default
        return int(n) if n == int(n) else n
    except (TypeError, ValueError, OverflowError):
        return default


def _norm_timeout(v) -> float:
    n = _to_number(v, 0)
    if not (n and n > 0):
        return 0
    return min(n, 1440)          # v1.10.29：单任务超时上限 1440 分钟（与界面步进器一致）


def _norm_refresh(v) -> str:
    n = norm_hhmm(v)
    return n if n else ""


def sanitize_queue(q: dict) -> bool:
    """就地清洗 queue 段（幂等）；返回是否发生了修改。"""
    if not isinstance(q, dict):
        return False
    changed = False

    # ---- 标签 ----
    raw_tags = q.get("tags")
    if not isinstance(raw_tags, list):
        raw_tags = []
        changed = True
    raw_by_id: Dict[str, dict] = {}
    for t in raw_tags:
        if isinstance(t, dict) and isinstance(t.get("id"), str) and t["id"].strip():
            raw_by_id.setdefault(t["id"].strip(), t)

    tags_out: List[dict] = []
    used_ids = set()
    used_names = set()

    # 内置标签：必须存在，名称/类型/builtin 锁定
    for bt in DEFAULT_TAGS:
        src = raw_by_id.get(bt["id"])
        if src is None:
            changed = True
        elif (src.get("name") != bt["name"] or src.get("kind") != bt["kind"]
              or src.get("builtin") is not True):
            changed = True
        tags_out.append(dict(bt))
        used_ids.add(bt["id"])
        used_names.add(bt["name"])

    # 自定义标签
    for t in raw_tags:
        if not isinstance(t, dict):
            changed = True
            continue
        tid = t.get("id")
        if not isinstance(tid, str) or not tid.strip():
            changed = True
            continue
        tid = tid.strip()
        if tid in used_ids or tid in BUILTIN_TAG_IDS:
            changed = True
            continue
        name = str(t.get("name") or "").strip()
        if not name:
            changed = True
            continue
        kind = t.get("kind")
        if kind not in TAG_KINDS:
            changed = True
            continue
        base = name
        n = 2
        while name in used_names:
            name = "%s (%d)" % (base, n)
            n += 1
            changed = True
        tags_out.append({"id": tid, "name": name, "kind": kind, "builtin": False})
        used_ids.add(tid)
        used_names.add(name)
    q["tags"] = tags_out
    tag_ids = used_ids

    # ---- 队列项 ----
    raw_items = q.get("items")
    if not isinstance(raw_items, list):
        raw_items = []
        changed = True
    items_out: List[dict] = []
    used_item_ids = set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            changed = True
            continue
        it = dict(raw)
        iid = it.get("id")
        if not isinstance(iid, str) or not iid.strip() or iid.strip() in used_item_ids:
            iid = _new_id("q_")
            changed = True
        iid = iid.strip()
        used_item_ids.add(iid)

        path = it.get("path")
        path = path.strip() if isinstance(path, str) else ""
        if path != (raw.get("path") if isinstance(raw.get("path"), str) else ""):
            changed = True

        name = it.get("name")
        if not isinstance(name, str) or not name.strip():
            name = os.path.basename(path) or "未命名任务"
            changed = True
        name = name.strip()

        typ = it.get("type")
        if typ not in ITEM_TYPES:
            typ = _infer_item_type(path)
            changed = True

        args = it.get("args") if isinstance(it.get("args"), str) else ""
        workdir = it.get("workdir") if isinstance(it.get("workdir"), str) else ""

        timeout_min = _norm_timeout(it.get("timeout_min", 0))
        refresh_time = _norm_refresh(it.get("refresh_time", ""))
        if refresh_time != (it.get("refresh_time") if isinstance(it.get("refresh_time"), str) else ""):
            changed = True

        raw_item_tags = it.get("tags")
        if not isinstance(raw_item_tags, list):
            raw_item_tags = []
        cleaned_tags: List[str] = []
        kinds_seen = set()
        first_kind = None
        for tid in raw_item_tags:
            if not isinstance(tid, str) or tid not in tag_ids:
                changed = True
                continue
            t = next((x for x in tags_out if x["id"] == tid), None)
            if t is None:
                changed = True
                continue
            if first_kind is None:
                first_kind = t["kind"]
            if t["kind"] != first_kind:
                changed = True          # 混类型：保留第一个标签所属类型组
                continue
            if tid not in cleaned_tags:
                cleaned_tags.append(tid)
            kinds_seen.add(t["kind"])

        enabled = it.get("enabled", True)
        if not isinstance(enabled, bool):
            enabled = bool(enabled)
            changed = True

        items_out.append({
            "id": iid, "name": name, "path": path, "type": typ,
            "args": args, "workdir": workdir, "timeout_min": timeout_min,
            "refresh_time": refresh_time, "tags": cleaned_tags,
            "enabled": enabled,
            "deps": [str(d or "").strip()
                     for d in (raw.get("deps") or [] if isinstance(raw.get("deps"), list) else [])],
            "program": (str(raw.get("program") or "").strip()
                        if isinstance(raw.get("program"), str) else ""),
        })
        if not isinstance(raw.get("program"), str) and raw.get("program"):
            changed = True
    q["items"] = items_out

    # ---- 任务依赖（v1.10.45）：deps 只保留真实存在的任务 id，去自身/去重；
    # 成环的整链清空（否则调度互相等待会死锁）。----
    id_set = {x["id"] for x in items_out}
    graph: Dict[str, List[str]] = {}
    for x in items_out:
        cleaned: List[str] = []
        for d in x.get("deps") or []:
            if d and d in id_set and d != x["id"] and d not in cleaned:
                cleaned.append(d)
        if cleaned != (x.get("deps") or []):
            x["deps"] = cleaned
            changed = True
        graph[x["id"]] = cleaned

    def _reaches_self(nid: str) -> bool:
        stack = list(graph.get(nid) or [])
        seen: set = set()
        while stack:
            u = stack.pop()
            if u == nid:
                return True
            if u in seen:
                continue
            seen.add(u)
            stack.extend(graph.get(u) or [])
        return False

    for x in items_out:
        if _reaches_self(x["id"]):
            if x.get("deps"):
                x["deps"] = []
                changed = True

    # ---- 全局设置 ----
    raw_s = q.get("settings")
    if not isinstance(raw_s, dict):
        raw_s = {}
        changed = True
    s_out = dict(DEFAULT_SETTINGS)
    rt = norm_hhmm(raw_s.get("default_refresh_time"))
    if rt:
        s_out["default_refresh_time"] = rt
    tmo = _to_number(raw_s.get("default_timeout_min"), 30)
    if tmo and tmo > 0:
        s_out["default_timeout_min"] = max(1, min(1440, tmo))
    bgd = _to_number(raw_s.get("bg_delay_sec"), 3)
    if bgd >= 0:
        s_out["bg_delay_sec"] = max(0, min(60, bgd))
    brt = _to_number(raw_s.get("bg_ready_timeout_sec"), 60)
    if brt >= 0:
        s_out["bg_ready_timeout_sec"] = int(min(600, brt))
    else:
        s_out["bg_ready_timeout_sec"] = 60
    mr = _to_number(raw_s.get("max_retries"), 1)
    if mr >= 0:
        s_out["max_retries"] = max(0, min(10, int(mr)))
    rds = _to_number(raw_s.get("retry_delay_sec"), 30)
    if rds >= 0:
        s_out["retry_delay_sec"] = int(min(3600, rds))
    else:
        s_out["retry_delay_sec"] = 30
    cc = _to_number(raw_s.get("concurrency"), 2)
    s_out["concurrency"] = max(1, min(2, int(cc) if cc else 2))
    s_out["show_completed"] = bool(raw_s.get("show_completed", False))
    fm = str(raw_s.get("finish_mode") or "").strip().lower()
    s_out["finish_mode"] = fm if fm in FINISH_MODES else "script_closed"
    s_out["quit_after_run"] = bool(raw_s.get("quit_after_run", True))
    s_out["auto_rerun"] = bool(raw_s.get("auto_rerun", True))
    s_out["final_check"] = bool(raw_s.get("final_check", True))
    s_out["final_check_notify"] = bool(raw_s.get("final_check_notify", False))
    # v1.10.51：补回清洗时漏拷的两个开关（win_notify_failed 此前保存后会被
    # 重置回默认 true；wegame_login_notify 为本次新增）
    s_out["win_notify_failed"] = bool(raw_s.get("win_notify_failed", True))
    s_out["wegame_login_notify"] = bool(raw_s.get("wegame_login_notify", True))
    # v1.10.55：调度异常中止推送开关（与 win_notify_failed 同批补齐，防清洗丢键）
    s_out["abort_notify"] = bool(raw_s.get("abort_notify", True))
    # v1.10.53 智能看护设置
    s_out["adaptive_timeout"] = bool(raw_s.get("adaptive_timeout", True))
    stm = _to_number(raw_s.get("silence_timeout_min"), 3)
    s_out["silence_timeout_min"] = max(0, min(240, int(stm))) if stm is not None else 3
    rll = _to_number(raw_s.get("repeat_line_limit"), DEFAULT_REPEAT_LINE_LIMIT)
    s_out["repeat_line_limit"] = (max(0, min(1000, int(rll)))
                                  if rll is not None else DEFAULT_REPEAT_LINE_LIMIT)
    s_out["fail_detect"] = bool(raw_s.get("fail_detect", True))
    fdg = _to_number(raw_s.get("fail_detect_grace_sec"), 30)
    s_out["fail_detect_grace_sec"] = max(5, min(600, int(fdg))) if fdg is not None else 30
    s_out["failshot"] = bool(raw_s.get("failshot", True))
    s_out["ace_cleanup"] = bool(raw_s.get("ace_cleanup", True))
    # v1.10.46：队列每天自动执行时刻 + 当天闸门
    s_out["queue_auto_time"] = norm_hhmm(raw_s.get("queue_auto_time")) or ""
    s_out["queue_auto_last"] = str(raw_s.get("queue_auto_last") or "").strip()[:10]
    # 定时强制暂停规则：时间合法 + 动作合法 + 去重，最多 30 条
    raw_rules = raw_s.get("force_pause_rules")
    rules_out = []
    seen_rules = set()
    if isinstance(raw_rules, (list, tuple)):
        for r in raw_rules:
            if len(rules_out) >= PAUSE_RULES_MAX:
                break
            if not isinstance(r, dict):
                continue
            t = norm_hhmm(r.get("time"))
            act = str(r.get("action") or "").strip().lower()
            if not t or act not in PAUSE_ACTION_TEXT:
                continue
            key = t
            if key in seen_rules:
                continue
            seen_rules.add(key)
            rules_out.append({"time": t, "action": act})
    s_out["force_pause_rules"] = rules_out
    fpd = _to_number(raw_s.get("force_pause_delay_sec"), 30)
    s_out["force_pause_delay_sec"] = int(max(5, min(600, fpd))) if fpd else 30
    if s_out != raw_s:
        changed = True
    q["settings"] = s_out

    return changed


def queue_cfg(cfg: dict) -> dict:
    """取/补齐主配置里的 queue 段（懒初始化 + 清洗，同 automation_cfg 模式）。"""
    q = cfg.get("queue")
    if not isinstance(q, dict):
        q = default_queue_cfg()
        cfg["queue"] = q
        return q
    sanitize_queue(q)
    return q


# ==================== 标签模型 ====================

def find_tag(tags: List[dict], tag_id: str) -> Optional[dict]:
    for t in tags or []:
        if isinstance(t, dict) and t.get("id") == tag_id:
            return t
    return None


def tag_kind_of_ids(tag_ids: List[str], tags: List[dict]) -> str:
    """返回标签组的运行状态：""（无标签）/ "normal" / "special" / "exclusive"。"""
    for tid in tag_ids or []:
        t = find_tag(tags, tid)
        if t is not None and t.get("kind") in TAG_KINDS:
            return t["kind"]
    return ""


def validate_item_tags(tag_ids, tags: List[dict]) -> Tuple[bool, List[str], str]:
    """校验任务的标签组：丢弃未知 id、去重；三种运行状态混用 → 拒绝。"""
    known: List[str] = []
    kinds = set()
    for tid in tag_ids or []:
        if not isinstance(tid, str) or tid in known:
            continue
        t = find_tag(tags, tid)
        if t is None:
            continue
        known.append(tid)
        kinds.add(t.get("kind"))
    if len(kinds) > 1:
        return False, [], "运行状态不能混选：前台 / 后台 / 单独运行三类互斥"
    return True, known, ""


def item_sched_kind(tag_ids: List[str], tags: List[dict]) -> str:
    """调度归类：后台类 → 后台；单独运行 → 独占；前台类 / 无标签 → 前台（保守）。"""
    k = tag_kind_of_ids(tag_ids, tags)
    if k == KIND_NORMAL:
        return SCHED_BG
    if k == KIND_EXCLUSIVE:
        return SCHED_SOLO
    return SCHED_FG


def default_item_tags(tags: List[dict]) -> List[str]:
    """新程序默认打「前台标签」。"""
    if find_tag(tags, DEFAULT_FOREGROUND_TAG) is not None:
        return [DEFAULT_FOREGROUND_TAG]
    return []


def add_tag(cfg: dict, name: str, kind: str) -> Tuple[bool, object]:
    q = queue_cfg(cfg)
    name = str(name or "").strip()
    if not name:
        return False, "请填写标签名称"
    if kind not in TAG_KINDS:
        return False, "标签类型无效"
    if any(t.get("name") == name for t in q["tags"]):
        return False, "已存在同名标签"
    tag = {"id": _new_id("tag_"), "name": name, "kind": kind, "builtin": False}
    q["tags"].append(tag)
    return True, tag


def rename_tag(cfg: dict, tag_id: str, new_name: str) -> Tuple[bool, str]:
    q = queue_cfg(cfg)
    t = find_tag(q["tags"], tag_id)
    if t is None:
        return False, "标签不存在"
    if t.get("builtin"):
        return False, "内置标签名称不可修改"
    new_name = str(new_name or "").strip()
    if not new_name:
        return False, "请填写标签名称"
    if any(x.get("name") == new_name and x.get("id") != tag_id for x in q["tags"]):
        return False, "已存在同名标签"
    t["name"] = new_name
    return True, ""


def change_tag_kind(cfg: dict, tag_id: str, kind: str) -> Tuple[bool, str]:
    q = queue_cfg(cfg)
    t = find_tag(q["tags"], tag_id)
    if t is None:
        return False, "标签不存在"
    if t.get("builtin"):
        return False, "内置标签类型不可修改"
    if kind not in TAG_KINDS:
        return False, "标签类型无效"
    if t.get("kind") == kind:
        return True, ""
    # 校验：引用该标签的任务里，若还有另一类型的标签 → 拒绝
    conflicts = []
    for it in q["items"]:
        tids = it.get("tags") or []
        if tag_id not in tids:
            continue
        for other in tids:
            if other == tag_id:
                continue
            ot = find_tag(q["tags"], other)
            if ot is not None and ot.get("kind") != kind:
                conflicts.append(it.get("name") or it.get("id") or "?")
                break
    if conflicts:
        return False, "任务「%s」同时含另一类型标签，不能改类型" % "、".join(conflicts)
    t["kind"] = kind
    return True, ""


def delete_tag(cfg: dict, tag_id: str) -> Tuple[bool, str]:
    q = queue_cfg(cfg)
    t = find_tag(q["tags"], tag_id)
    if t is None:
        return False, "标签不存在"
    if t.get("builtin"):
        return False, "内置标签不可删除"
    q["tags"] = [x for x in q["tags"] if x.get("id") != tag_id]
    for it in q["items"]:
        it["tags"] = [x for x in (it.get("tags") or []) if x != tag_id]
    return True, ""


def resolve_tag_names(cfg: dict, names) -> Tuple[bool, List[str], List[str], str]:
    """CLI --tag：标签名 → id 列表。未知名字返回 ok=False。"""
    q = queue_cfg(cfg)
    ids: List[str] = []
    unknown: List[str] = []
    for raw in names or []:
        n = str(raw or "").strip()
        if not n:
            continue
        hit = next((t for t in q["tags"] if t.get("name") == n), None)
        if hit is None:
            unknown.append(n)
        elif hit["id"] not in ids:
            ids.append(hit["id"])
    if unknown:
        return False, ids, unknown, "未知标签：%s" % "、".join(unknown)
    return True, ids, [], ""


def tag_names_of_ids(tag_ids, tags: List[dict]) -> List[str]:
    """标签 id 列表 → 名称列表（用于界面提示「正在按 xx 标签筛选」）。"""
    out: List[str] = []
    for tid in tag_ids or []:
        t = find_tag(tags, tid)
        if t is not None and t.get("name") not in out:
            out.append(str(t.get("name") or tid))
    return out


def resolve_item_refs(cfg: dict, refs) -> Tuple[bool, List[str], str]:
    """把命令行 --item 传入的任务名 / 任务 id 解析成队列 item_id 列表（v1.10.30）。"""
    want = [str(r).strip() for r in (refs or []) if str(r or "").strip()]
    if not want:
        return True, [], ""
    items = queue_cfg(cfg)["items"]
    by_id = {str(it.get("id") or ""): it for it in items}
    out: List[str] = []
    unknown: List[str] = []
    for ref in want:
        if ref in by_id:
            if ref not in out:
                out.append(ref)
            continue
        hit = [str(it.get("id") or "") for it in items
               if str(it.get("name") or "").strip() == ref]
        if not hit:
            hit = [str(it.get("id") or "") for it in items
                   if str(it.get("name") or "").strip().lower() == ref.lower()]
        if not hit:
            unknown.append(ref)
            continue
        for iid in hit:
            if iid and iid not in out:
                out.append(iid)
    if unknown:
        avail = "、".join(str(it.get("name") or it.get("id") or "")
                          for it in items) or "无"
        return False, [], "未找到队列任务：%s（可用任务：%s）" % (
            "、".join(unknown), avail)
    return True, out, ""


# ==================== 队列项 CRUD ====================

def _normalize_item_fields(data: dict, tags: List[dict],
                           items: Optional[List[dict]] = None,
                           exclude_id: str = "") -> Tuple[bool, dict, str]:
    """校验并规范化 add/update 的字段（不含 id）。

    program（v1.10.11）：引用的程序库条目名（空 = 独立手动任务）。引用任务执行时
    path/args/type/interpreter 以程序库当前值为准（实时同步），本条目上的字段仅作
    展示快照。
    deps（v1.10.45）：前置任务 id 列表；只保留真实存在的其它任务 id，去自身/去重。
    """
    data = data or {}
    path = str(data.get("path") or "").strip()
    if not path:
        return False, {}, "请填写程序路径"
    typ = data.get("type")
    if typ not in ITEM_TYPES:
        typ = _infer_item_type(path)
    rt_raw = data.get("refresh_time", "")
    rt = norm_hhmm(rt_raw)
    if rt is None:
        return False, {}, "刷新时间格式应为 HH:MM（如 04:00），留空表示用全局默认"
    tag_ids = data.get("tags")
    if tag_ids is None:
        tag_ids = default_item_tags(tags)
    ok, cleaned, err = validate_item_tags(tag_ids, tags)
    if not ok:
        return False, {}, err
    name = str(data.get("name") or "").strip() or os.path.basename(path) or "未命名任务"
    # 依赖：只留存在的其它任务 id（顺序保持用户选择，去重）
    valid_ids = {str(x.get("id") or "") for x in (items or []) if x.get("id")}
    deps: List[str] = []
    for d in (data.get("deps") or []):
        d = str(d or "").strip()
        if (d and d in valid_ids and d != exclude_id and d not in deps):
            deps.append(d)
    return True, {
        "name": name, "path": path, "type": typ,
        "args": str(data.get("args") or "").strip(),
        "workdir": str(data.get("workdir") or "").strip(),
        "timeout_min": _norm_timeout(data.get("timeout_min", 0)),
        "refresh_time": rt, "tags": cleaned,
        "enabled": bool(data.get("enabled", True)),
        "deps": deps,
        "program": str(data.get("program") or "").strip(),
    }, ""


def add_item(cfg: dict, data: dict) -> Tuple[bool, object]:
    q = queue_cfg(cfg)
    ok, fields, err = _normalize_item_fields(data, q["tags"], items=q["items"])
    if not ok:
        return False, err
    item = {"id": _new_id("q_")}
    item.update(fields)
    q["items"].append(item)
    return True, item


def get_item(cfg: dict, item_id: str) -> Optional[dict]:
    q = queue_cfg(cfg)
    for it in q["items"]:
        if it.get("id") == item_id:
            return it
    return None


def update_item(cfg: dict, item_id: str, data: dict) -> Tuple[bool, str]:
    q = queue_cfg(cfg)
    it = get_item(cfg, item_id)
    if it is None:
        return False, "任务不存在"
    merged = dict(it)
    merged.update(data or {})
    ok, fields, err = _normalize_item_fields(merged, q["tags"],
                                             items=q["items"], exclude_id=item_id)
    if not ok:
        return False, err
    it.update(fields)
    return True, ""


def delete_item(cfg: dict, item_id: str) -> Tuple[bool, str]:
    q = queue_cfg(cfg)
    before = len(q["items"])
    q["items"] = [it for it in q["items"] if it.get("id") != item_id]
    if len(q["items"]) == before:
        return False, "任务不存在"
    remove_item_state(item_id)
    return True, ""


# ==================== 程序库引用（v1.10.11） ====================

def resolve_program_ref(cfg: dict, program_name: str) -> Optional[dict]:
    """按名称在程序库里解析条目。

    同名条目与 automation.get_programs 一致：保留最后一个。返回
    {name,path,args,type,interpreter,game_process,priority}；找不到返回 None。
    """
    a = cfg.get("automation")
    if not isinstance(a, dict):
        return None
    raw = a.get("programs")
    if not isinstance(raw, list):
        return None
    want = str(program_name or "").strip()
    hit: Optional[dict] = None
    for d in raw:
        if not isinstance(d, dict):
            continue
        if str(d.get("name") or "").strip() == want:
            hit = d
    if hit is None:
        return None
    t = str(hit.get("type") or "exe").strip()
    if t not in ITEM_TYPES:
        t = _infer_item_type(str(hit.get("path") or ""))
    return {
        "name": str(hit.get("name") or "").strip(),
        "path": str(hit.get("path") or "").strip(),
        "args": str(hit.get("args") or "").strip(),
        "type": t,
        "interpreter": str(hit.get("interpreter") or "").strip(),
        "game_process": str(hit.get("game_process") or "").strip(),
        "priority": automation.norm_priority(hit.get("priority")),
    }


def items_referencing_program(cfg: dict, program_name: str) -> List[dict]:
    """列出引用指定程序库条目的队列任务（供删除程序时提示）。"""
    want = str(program_name or "").strip()
    return [it for it in queue_cfg(cfg)["items"]
            if str(it.get("program") or "").strip() == want]


def rename_program_ref(cfg: dict, old: str, new: str) -> int:
    """程序库改名后级联同步队列任务的引用；返回同步的任务数。"""
    old = str(old or "").strip()
    new = str(new or "").strip()
    if not old or not new or old == new:
        return 0
    n = 0
    for it in queue_cfg(cfg)["items"]:
        if str(it.get("program") or "").strip() == old:
            it["program"] = new
            n += 1
    return n


def move_item(cfg: dict, item_id: str, delta: int) -> bool:
    q = queue_cfg(cfg)
    items = q["items"]
    idx = next((i for i, it in enumerate(items) if it.get("id") == item_id), -1)
    if idx < 0:
        return False
    j = idx + int(delta)
    if not (0 <= j < len(items)):
        return False
    items[idx], items[j] = items[j], items[idx]
    return True


def set_item_enabled(cfg: dict, item_id: str, enabled: bool) -> bool:
    it = get_item(cfg, item_id)
    if it is None:
        return False
    it["enabled"] = bool(enabled)
    return True


# ==================== 运行状态 ====================

_STATE_LOCK = threading.RLock()


def state_path() -> str:
    return os.path.join(core.cache_dir(), "queue_state.json")


def default_state() -> dict:
    # v1.10.53：emu_dirty = 关闭失败、标记为异常待清理的 MuMu 多开号列表
    return {"version": STATE_VERSION, "items": {}, "last_run": None,
            "emu_dirty": [], "updated_at": 0}


def _sanitize_state(st) -> dict:
    out = default_state()
    if not isinstance(st, dict):
        return out
    raw_items = st.get("items")
    if isinstance(raw_items, dict):
        for k, v in raw_items.items():
            if not isinstance(k, str) or not k:
                continue
            if not isinstance(v, dict):
                v = {}
            ls = v.get("last_success") if isinstance(v.get("last_success"), str) else ""
            lf = v.get("last_failure") if isinstance(v.get("last_failure"), str) else ""
            fc = _to_number(v.get("fail_count", 0), 0)
            fc = max(0, int(fc))
            status = v.get("last_status") if isinstance(v.get("last_status"), str) else ""
            erd = v.get("extra_retry_date") if isinstance(v.get("extra_retry_date"), str) else ""
            ard = v.get("auto_rerun_date") if isinstance(v.get("auto_rerun_date"), str) else ""
            arc = v.get("auto_rerun_cycle") if isinstance(v.get("auto_rerun_cycle"), str) else ""
            # v1.10.53：成功耗时历史（自适应超时用，按进度取整秒，保留最近 20 次）
            durs: List[int] = []
            if isinstance(v.get("durations"), list):
                for x in v.get("durations"):
                    try:
                        n = int(float(x))
                    except (TypeError, ValueError):
                        continue
                    if 0 <= n <= 1440 * 60:
                        durs.append(n)
            durs = durs[-DURATION_HISTORY_MAX:]
            ltail = v.get("last_output_tail") if isinstance(v.get("last_output_tail"), str) else ""
            out["items"][k] = {"last_success": ls, "last_failure": lf,
                               "fail_count": fc, "last_status": status,
                               "extra_retry_date": erd,
                               "auto_rerun_date": ard,
                               "auto_rerun_cycle": arc,
                               "durations": durs,
                               "last_output_tail": ltail}
    lr = st.get("last_run")
    if isinstance(lr, dict):
        entries = []
        for e in (lr.get("entries") if isinstance(lr.get("entries"), list) else []):
            if not isinstance(e, dict):
                continue
            entries.append({
                "item_id": str(e.get("item_id") or ""),
                "name": str(e.get("name") or ""),
                "path": str(e.get("path") or ""),
                "kind": e.get("kind") if e.get("kind") in (SCHED_BG, SCHED_FG, SCHED_SOLO) else SCHED_FG,
                "status": str(e.get("status") or "pending"),
                "attempt": max(0, int(_to_number(e.get("attempt", 0), 0))),
                "started_at": str(e.get("started_at") or ""),
                "ended_at": str(e.get("ended_at") or ""),
                "elapsed_sec": max(0, int(_to_number(e.get("elapsed_sec", 0), 0))),
                "detail": str(e.get("detail") or ""),
            })
        out["last_run"] = {
            "run_id": str(lr.get("run_id") or ""),
            "trigger": str(lr.get("trigger") or ""),
            "started_at": str(lr.get("started_at") or ""),
            "ended_at": str(lr.get("ended_at") or ""),
            "status": str(lr.get("status") or ""),
            "entries": entries,
        }
    out["updated_at"] = _to_number(st.get("updated_at", 0), 0)
    # v1.10.53：关闭失败、待清理的 MuMu 多开号
    dirty = []
    if isinstance(st.get("emu_dirty"), list):
        for x in st.get("emu_dirty"):
            try:
                idx = int(x)
            except (TypeError, ValueError):
                continue
            if idx >= 0 and idx not in dirty:
                dirty.append(idx)
    out["emu_dirty"] = dirty
    return out


def load_queue_state() -> dict:
    p = state_path()
    try:
        with open(p, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return _sanitize_state(raw)
    except FileNotFoundError:
        return default_state()
    except Exception:
        # 损坏：留一份 .corrupt 再回默认（同 notify_state.json 约定）
        try:
            shutil.copy2(p, p + ".corrupt")
        except Exception:
            pass
        return default_state()


def save_queue_state(st: dict) -> bool:
    """原子写：临时文件 + fsync + os.replace（按 pid 命名临时文件）。"""
    try:
        st["updated_at"] = time.time()
        p = state_path()
        tmp = "%s.%d.tmp" % (p, os.getpid())
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with _STATE_LOCK:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(st, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
        return True
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return False


def item_state(st: dict, item_id: str) -> dict:
    """取某任务的运行状态（缺省值补齐）。"""
    v = (st.get("items") or {}).get(item_id)
    if not isinstance(v, dict):
        return {"last_success": "", "last_failure": "", "fail_count": 0,
                "last_status": "", "extra_retry_date": "",
                "auto_rerun_date": "", "auto_rerun_cycle": "",
                "last_output_tail": "", "durations": []}
    durs = []
    if isinstance(v.get("durations"), list):
        for x in v.get("durations"):
            try:
                durs.append(int(float(x)))
            except (TypeError, ValueError):
                continue
    return {
        "last_success": v.get("last_success") if isinstance(v.get("last_success"), str) else "",
        "last_failure": v.get("last_failure") if isinstance(v.get("last_failure"), str) else "",
        "fail_count": max(0, int(_to_number(v.get("fail_count", 0), 0))),
        "last_status": v.get("last_status") if isinstance(v.get("last_status"), str) else "",
        "extra_retry_date": (v.get("extra_retry_date")
                             if isinstance(v.get("extra_retry_date"), str) else ""),
        "auto_rerun_date": (v.get("auto_rerun_date")
                            if isinstance(v.get("auto_rerun_date"), str) else ""),
        "auto_rerun_cycle": (v.get("auto_rerun_cycle")
                             if isinstance(v.get("auto_rerun_cycle"), str) else ""),
        "last_output_tail": (v.get("last_output_tail")
                             if isinstance(v.get("last_output_tail"), str) else ""),
        "durations": durs[-DURATION_HISTORY_MAX:],
    }


def set_item_state(st: dict, item_id: str, **fields) -> dict:
    cur = item_state(st, item_id)
    cur.update(fields)
    st.setdefault("items", {})[item_id] = cur
    return cur


def remove_item_state(item_id: str) -> None:
    """删除队列项时级联清掉它的运行状态。"""
    st = load_queue_state()
    if item_id in (st.get("items") or {}):
        st["items"].pop(item_id, None)
        save_queue_state(st)


def last_queue_run_records() -> dict:
    """从 queue_state 的 last_run 提取每个程序最近的运行记录（v1.10.35）。

    返回 {名称: {"time": "MM-DD HH:MM", "status", "detail", "attempt",
    "ts", "source": "queue"}}；名称优先用关联程序库条目名（program），
    否则任务名。供程序库页展示最近运行记录。"""
    out: Dict[str, dict] = {}
    lr = (load_queue_state().get("last_run") or {})
    if not isinstance(lr, dict):
        return out
    for e in (lr.get("entries") or []):
        if not isinstance(e, dict):
            continue
        status = str(e.get("status") or "")
        if status not in ("done", "failed", "timeout", "skipped", "running"):
            continue
        ended = str(e.get("ended_at") or "")
        ts = parse_time(ended) or 0.0
        name = (str(e.get("program") or "").strip()
                or str(e.get("name") or "").strip())
        if not name:
            continue
        cur = out.get(name)
        if cur is None or ts >= float(cur.get("ts") or 0.0):
            out[name] = {"time": ended[5:16] if len(ended) >= 16 else ended,
                         "status": status,
                         "detail": str(e.get("detail") or ""),
                         "attempt": max(0, int(_to_number(e.get("attempt", 0), 0))),
                         "ts": ts, "source": "queue"}
    return out


# ==================== 可执行判定 ====================

def item_refresh_time(item: dict, settings: dict) -> str:
    """单程序覆盖优先，常见二游默认表其次，全局默认兜底。"""
    rt = norm_hhmm(item.get("refresh_time", ""))
    if rt:
        return rt
    name = str(item.get("program") or item.get("name") or "").strip()
    if name:
        rt = norm_hhmm(core.game_daily_refresh_time(name))
        if rt:
            return rt
    return (settings or {}).get("default_refresh_time") or DEFAULT_SETTINGS["default_refresh_time"]


def item_timeout_min(item: dict, settings: dict) -> float:
    t = _to_number(item.get("timeout_min", 0), 0)
    if t and t > 0:
        return float(t)
    d = _to_number((settings or {}).get("default_timeout_min"), DEFAULT_SETTINGS["default_timeout_min"])
    return float(d) if d and d > 0 else float(DEFAULT_SETTINGS["default_timeout_min"])


def judge_executable(item: dict, st: dict, settings: dict,
                     now: Optional[float] = None) -> Tuple[bool, str]:
    """返回 (是否可执行, 原因文案)。

    规则（v1.10.11 起「失败也算执行一次」）：
      - 停用 / 无路径 → 不可执行；
      - 无上次成功与上次失败 → 首次运行，可执行；
      - 上次成功 >= 最近刷新点 → 本周期已完成，跳过（优先于失败记录）；
      - 上次失败 >= 刷新点 → 本周期已执行过（失败不再自动重试），跳过；
        （本轮运行内的自动重跑不受影响——那是同一次执行会话内的内存行为）
      - 都早于刷新点 → 可执行（已过刷新点待运行）。
    fail_count 只作记录。
    """
    now = time.time() if now is None else now
    if not item.get("enabled", True):
        return False, "已停用"
    if not str(item.get("path") or "").strip():
        return False, "未填写程序路径"
    settings = settings or {}
    rp = latest_refresh_point(now, item_refresh_time(item, settings))
    rp_txt = time.strftime("%m-%d %H:%M", time.localtime(rp))
    last_success = parse_time((st or {}).get("last_success", ""))
    last_failure = parse_time((st or {}).get("last_failure", ""))
    if last_success is None and last_failure is None:
        return True, "首次运行"
    if last_success is not None and last_success >= rp:
        return False, "本周期已完成（上次成功 %s，刷新点 %s）" % (
            (st or {}).get("last_success", ""), rp_txt)
    if last_failure is not None and last_failure >= rp:
        return False, "本周期已执行过（上次失败 %s，刷新点 %s）；到刷新点后会自动重试" % (
            (st or {}).get("last_failure", ""), rp_txt)
    return True, "已过刷新点，待运行"


# 执行列表优先级三档（v1.10.17）：数字越小越先执行
PLAN_PRIORITY_TEXT = ("最近未运行", "今日运行", "日志检查未完成")


def _check_failed_for(checks: dict, item: dict, prog_name: str = "",
                      prog: Optional[dict] = None) -> bool:
    """DailyChecker 日志检查结果是否判该任务「未完成 / 失败」（v1.10.17）。

    checks：{游戏名: "done"|"failed"|"unknown"}（最近一次检查）；按任务名、
    关联程序库条目名依次匹配。没传检查结果 → 一律不算失败。
    """
    if not checks:
        return False
    cands = [str(item.get("name") or "").strip(), str(prog_name or "").strip()]
    if isinstance(prog, dict):
        cands.append(str(prog.get("name") or "").strip())
    for c in cands:
        if c and str(checks.get(c) or "").strip().lower() == "failed":
            return True
    return False


def check_queue_cycles(cfg: dict, now: Optional[float] = None,
                       engine=None) -> dict:
    """按每个任务自己的日常刷新时间核对「当周期日志」是否已完成（v1.10.26）。

    返回 {item_id: {"source": "log"|"state", "match_ts": float, "rp": float,
                    "game": str, "detail": str}}：
      - 任务能对应到检查清单里的程序（任务名 / 关联程序名 / 程序库名）→ 用日志
        规则扫描 [最近刷新点, now] 内修改过的日志，match_ts = 最新命中文件时间；
        只有 match_ts >= 刷新点才算本周期已完成；
      - 对应不到日志项目的任务 → source="state"，由队列记录（上次成功/失败）兜底。
    纯扫描，不改页面/历史/无错天数；可在界面线程同步调用（只读当天日志）。
    """
    q = queue_cfg(cfg)
    settings = q["settings"]
    now = time.time() if now is None else now
    try:
        eng = engine if engine is not None else core.Engine(cfg)
    except Exception:
        eng = None
    cache: Dict[tuple, tuple] = {}
    out: Dict[str, dict] = {}
    for it in q["items"]:
        iid = str(it.get("id") or "")
        if not iid:
            continue
        rp = latest_refresh_point(now, item_refresh_time(it, settings))
        prog_name = str(it.get("program") or "").strip()
        prog = resolve_program_ref(cfg, prog_name) if prog_name else None
        cands = [it.get("name"), prog_name,
                 (prog or {}).get("name") if isinstance(prog, dict) else ""]
        # v1.10.27：任务名 / 程序名与检查项目不同名时，按程序路径兜底匹配
        paths = [it.get("path"),
                 (prog or {}).get("path") if isinstance(prog, dict) else ""]
        gname = core.match_game_name(cfg, cands, paths=paths)
        if not gname or eng is None:
            out[iid] = {"source": "state", "rp": rp}
            continue
        key = (gname, round(float(rp), 3))
        if key not in cache:
            try:
                done, ts, detail = eng.scan_cycle(gname, rp, now)
            except Exception as e:
                done, ts, detail = False, 0.0, str(e)
            cache[key] = (bool(done), float(ts or 0.0), str(detail or ""))
        done, ts, detail = cache[key]
        out[iid] = {
            "source": "log",
            "match_ts": ts if done else 0.0,
            "rp": rp,
            "game": gname,
            "detail": detail,
        }
    return out


def check_item_cycle(cfg: dict, entry: dict, now: Optional[float] = None,
                     engine=None) -> dict:
    """按单个队列任务的刷新时间核对当周期日志是否已完成（v1.10.50）。

    任务结束后单独检查对应程序的日常日志用；只读，不改页面/历史/无错天数。
    返回 {"source": "log"|"state", "match_ts": float, "rp": float,
          "game": str, "detail": str, "item_id": str}。
    """
    q = queue_cfg(cfg)
    settings = q["settings"]
    now = time.time() if now is None else now
    items = {str(it.get("id") or ""): it for it in q["items"]}
    iid = str((entry or {}).get("item_id") or "")
    it = items.get(iid) or (entry or {})
    rp = latest_refresh_point(now, item_refresh_time(it, settings))
    prog_name = str(it.get("program") or "").strip()
    prog = resolve_program_ref(cfg, prog_name) if prog_name else None
    cands = [it.get("name"), prog_name,
             (prog or {}).get("name") if isinstance(prog, dict) else ""]
    paths = [it.get("path"),
             (prog or {}).get("path") if isinstance(prog, dict) else ""]
    gname = core.match_game_name(cfg, cands, paths=paths)
    if not gname:
        return {"source": "state", "match_ts": 0.0, "rp": float(rp),
                "game": "", "detail": "未找到对应日常检查项目", "item_id": iid}
    eng = engine if engine is not None else core.Engine(cfg)
    try:
        done, ts, detail = eng.scan_cycle(gname, float(rp), now)
    except Exception as e:
        done, ts, detail = False, 0.0, str(e)
    return {"source": "log", "match_ts": float(ts or 0.0), "rp": float(rp),
            "game": gname, "detail": str(detail or ""), "item_id": iid,
            "done": bool(done)}


def describe_item_status(cfg: dict, item: dict, st: dict, settings: dict,
                         now: Optional[float] = None,
                         meta: Optional[dict] = None) -> Tuple[bool, str]:
    """队列卡片上的「可执行」状态与原因（v1.10.26，按手动点击执行口径）。

    有日志周期信息时：本周期日志已完成的显示不可执行；日志未完成的显示可执行
    （已执行过但日志仍未完成 → 手动重跑）；没有日志信息时退回旧 judge_executable。
    """
    now = time.time() if now is None else now
    if not item.get("enabled", True):
        return False, "已停用"
    prog_name = str(item.get("program") or "").strip()
    prog = resolve_program_ref(cfg, prog_name) if prog_name else None
    if prog_name and prog is None:
        return False, "程序库中不存在「%s」（已被删除或改名）" % prog_name
    path = str(item.get("path") or "").strip() or str((prog or {}).get("path") or "").strip()
    if not path:
        return False, "未填写程序路径"
    if not meta:
        ok, reason = judge_executable({**item, "path": path}, st, settings, now)
        if not ok and reason.startswith("本周期已执行过"):
            return True, "手动重跑 · " + reason
        return ok, reason
    settings = settings or {}
    rp = latest_refresh_point(now, item_refresh_time(item, settings))
    rp_txt = time.strftime("%m-%d %H:%M", time.localtime(rp))
    if str(meta.get("source") or "") == "log":
        match_ts = float(meta.get("match_ts") or 0.0)
        if match_ts >= rp:
            hit = time.strftime("%m-%d %H:%M", time.localtime(match_ts))
            return False, "本周期日志已完成（命中 %s，刷新点 %s）" % (hit, rp_txt)
        last_success = parse_time((st or {}).get("last_success", ""))
        last_failure = parse_time((st or {}).get("last_failure", ""))
        executed = max([t for t in (last_success, last_failure) if t is not None],
                       default=0.0) >= rp
        if executed:
            return True, "手动重跑 · 本周期日志未完成"
        return True, "本周期日志未完成 · 待执行"
    ok, reason = judge_executable({**item, "path": path}, st, settings, now)
    if not ok and reason.startswith("本周期已执行过"):
        return True, "手动重跑 · " + reason
    return ok, reason


def build_execution_plan(cfg: dict, st: Optional[dict] = None,
                         now: Optional[float] = None,
                         tag_ids: Optional[List[str]] = None,
                         check_states: Optional[dict] = None,
                         exclude_ids=None,
                         force_ids=None,
                         cycle_meta: Optional[dict] = None,
                         manual: bool = False,
                         only_ids=None
                         ) -> Tuple[List[dict], List[dict]]:
    """生成执行列表（v1.10.26：按「当周期日志是否完成」判定跳过/执行）。

    返回 (entries, skipped)。核心规则：
      - 停用 / 无路径 / 程序库缺失 / 不满足标签 → 跳过；
      - 当周期日志已完成（cycle_meta 的 match_ts >= 最近刷新点）→ 跳过；
        （没有日志项目的任务用队列记录兜底：上次成功 >= 刷新点算完成）
      - 当周期日志未完成：
          * 本轮还没执行过 → 执行；
          * 已执行过（失败/成功记录在刷新点之后）→ 自动重估时跳过，
            手动执行（manual=True）时强制再跑一次（不计自动重跑次数）；
          * force_ids（自动重跑候选）→ 强制加入，标记 auto_rerun=True；
      - cycle_meta=None 时保持旧版 judge_executable 语义（兼容旧调用/旧测试）。
    tag_ids 为 AND；check_states 只用于优先级分类（日志检查未完成排最后）。
    exclude_ids：已在本次执行列表里的任务，运行中重估时不重复入队。
    """
    q = queue_cfg(cfg)
    st_owned = st is None
    st = load_queue_state() if st is None else st
    now = time.time() if now is None else now
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    tag_map = q["tags"]
    settings = q["settings"]
    want = [t for t in (tag_ids or []) if isinstance(t, str) and t]
    checks = check_states or {}
    excl = {str(x) for x in (exclude_ids or []) if str(x or "").strip()}
    forced = {str(x) for x in (force_ids or []) if str(x or "").strip()}
    only = {str(x) for x in (only_ids or []) if str(x or "").strip()}
    cycle_mode = cycle_meta is not None
    entries: List[dict] = []
    skipped: List[dict] = []
    state_dirty = False
    for it in q["items"]:
        iid = it.get("id") or ""
        if iid and iid in excl:
            continue
        if only and iid not in only:
            continue          # v1.10.30：命令行 --item 指定的任务范围（其它任务不参与也不消耗状态）
        ist = item_state(st, iid)
        prog_name = str(it.get("program") or "").strip()
        prog = resolve_program_ref(cfg, prog_name) if prog_name else None
        if prog_name and prog is None:
            skipped.append({"item_id": iid, "name": it.get("name", ""),
                            "reason": "程序库中不存在「%s」（已被删除或改名），请编辑任务解除关联或改填路径"
                                      % prog_name, "executable": False})
            continue
        e_path = (prog or {}).get("path") or it.get("path") or ""
        if not it.get("enabled", True):
            skipped.append({"item_id": iid, "name": it.get("name", ""),
                            "reason": "已停用", "executable": False})
            continue
        if not str(e_path).strip():
            skipped.append({"item_id": iid, "name": it.get("name", ""),
                            "reason": "未填写程序路径", "executable": False})
            continue
        check_failed = _check_failed_for(checks, it, prog_name, prog)
        rp = latest_refresh_point(now, item_refresh_time(it, settings))
        rp_txt = time.strftime("%m-%d %H:%M", time.localtime(rp))
        extra_retry = False
        candidate_extra = False
        forced_here = False
        reason = ""

        if not cycle_mode:
            ok, reason = judge_executable(
                {**it, "path": str(it.get("path") or "").strip()
                 or (prog or {}).get("path", "")},
                ist, settings, now)
            if not ok:
                if iid in forced and (reason.startswith("本周期已完成")
                                      or reason.startswith("本周期已执行过")):
                    ok = True
                    forced_here = True
                    reason = "日志检查未完成 · 自动重跑"
                else:
                    candidate_extra = bool(
                        check_failed and reason.startswith("本周期已执行过")
                        and ist.get("extra_retry_date") != today)
                    if not candidate_extra:
                        skipped.append({"item_id": iid, "name": it.get("name", ""),
                                        "reason": reason, "executable": False})
                        continue
            if want and not all(t in (it.get("tags") or []) for t in want):
                skipped.append({"item_id": iid, "name": it.get("name", ""),
                                "reason": "不满足标签筛选", "executable": True})
                continue
            if candidate_extra:
                extra_retry = True
                reason = "日志检查未完成 · 补跑一次"
                if st_owned:
                    set_item_state(st, iid, extra_retry_date=today)
                    state_dirty = True
        else:
            meta = cycle_meta.get(iid) if isinstance(cycle_meta, dict) else None
            meta = meta if isinstance(meta, dict) else {}
            executed_this_cycle = False
            if str(meta.get("source") or "") == "log":
                match_ts = float(meta.get("match_ts") or 0.0)
                if match_ts >= rp:
                    hit_txt = time.strftime("%m-%d %H:%M", time.localtime(match_ts))
                    skipped.append({"item_id": iid, "name": it.get("name", ""),
                                    "reason": "本周期日志已完成（命中 %s，刷新点 %s）" % (hit_txt, rp_txt),
                                    "executable": False})
                    continue
                last_success = parse_time(ist.get("last_success", ""))
                last_failure = parse_time(ist.get("last_failure", ""))
                executed_this_cycle = max(
                    [t for t in (last_success, last_failure) if t is not None],
                    default=0.0) >= rp
                if want and not all(t in (it.get("tags") or []) for t in want):
                    skipped.append({"item_id": iid, "name": it.get("name", ""),
                                    "reason": "不满足标签筛选", "executable": True})
                    continue
                if iid in forced:
                    forced_here = True
                    reason = "日志检查未完成 · 自动重跑"
                elif manual:
                    reason = ("手动重跑 · 本周期日志未完成" if executed_this_cycle
                              else "本周期日志未完成 · 待执行")
                elif executed_this_cycle:
                    skipped.append({"item_id": iid, "name": it.get("name", ""),
                                    "reason": "本周期已执行过（本周期日志未完成，可手动重跑）",
                                    "executable": False})
                    continue
                else:
                    reason = "本周期日志未完成 · 待执行"
            else:
                ok, reason = judge_executable(
                    {**it, "path": str(it.get("path") or "").strip()
                     or (prog or {}).get("path", "")},
                    ist, settings, now)
                if not ok:
                    if iid in forced and (reason.startswith("本周期已完成")
                                          or reason.startswith("本周期已执行过")):
                        ok = True
                        forced_here = True
                        reason = "日志检查未完成 · 自动重跑"
                    elif manual and reason.startswith("本周期已执行过"):
                        ok = True
                        reason = "手动重跑 · " + reason
                    elif (check_failed and reason.startswith("本周期已执行过")
                          and ist.get("extra_retry_date") != today):
                        candidate_extra = True
                    else:
                        skipped.append({"item_id": iid, "name": it.get("name", ""),
                                        "reason": reason, "executable": False})
                        continue
                if want and not all(t in (it.get("tags") or []) for t in want):
                    skipped.append({"item_id": iid, "name": it.get("name", ""),
                                    "reason": "不满足标签筛选", "executable": True})
                    continue
                if candidate_extra:
                    extra_retry = True
                    reason = "日志检查未完成 · 补跑一次"
                    if st_owned:
                        set_item_state(st, iid, extra_retry_date=today)
                        state_dirty = True
        if not str(reason or "").strip():
            reason = "可执行"
        e_args = (prog or {}).get("args") if prog is not None else (it.get("args") or "")
        e_type = (prog or {}).get("type") if prog is not None else (it.get("type") or "exe")
        entries.append({
            "item_id": iid,
            "name": it.get("name") or os.path.basename(e_path) or "未命名任务",
            "path": e_path,
            "type": e_type or "exe",
            "args": e_args or "",
            "interpreter": (prog or {}).get("interpreter", "") if prog is not None else "",
            "workdir": it.get("workdir") or "",
            "timeout_min": item_timeout_min(it, settings),
            "timeout_custom": bool(_to_number(it.get("timeout_min", 0), 0) > 0),
            "tags": list(it.get("tags") or []),
            "deps": [str(d or "").strip() for d in (it.get("deps") or [])],
            "kind": item_sched_kind(it.get("tags") or [], tag_map),
            "program": prog_name,
            # v1.10.56：继承程序库优先级（high / medium / low）
            "prog_priority": (automation.norm_priority((prog or {}).get("priority"))
                              if prog is not None else "medium"),
            "game_process": (str((prog or {}).get("game_process") or "").strip()
                             if prog is not None else ""),
            # v1.10.20：模拟器游戏按 MuMu 设备分组（同设备串行）；PC 游戏空 → 回退程序名/任务名
            "game_key": compute_game_key({
                "game_process": (str((prog or {}).get("game_process") or "").strip()
                                 if prog is not None else ""),
                "path": e_path, "args": e_args or ""}),
            "check_failed": bool(check_failed),
            "extra_retry": extra_retry,
            "auto_rerun": bool(forced_here),
            "last_run": max(str(ist.get("last_success") or ""),
                            str(ist.get("last_failure") or "")),
            "status": "pending",
            "attempt": 0,
            "started_at": "",
            "ended_at": "",
            "elapsed_sec": 0,
            "detail": reason,
        })
    if state_dirty:
        save_queue_state(st)

    # 排序：程序库高/中/低优先 > 单独运行靠后 > 最近未运行 > 今日运行 >
    # 日志检查未完成（同档保持手动顺序）。低优先级另有调度门控，见 _fill。
    def _pkey(pair):
        idx, e = pair
        last = str(e.get("last_run") or "")
        if e.get("check_failed"):
            tier = 2
        elif last and last[:10] == today:
            tier = 1
        else:
            tier = 0
        e["priority"] = tier
        e["priority_txt"] = PLAN_PRIORITY_TEXT[tier]
        prank = automation.PRIORITY_RANK.get(
            automation.norm_priority(e.get("prog_priority")), 1)
        solo = 1 if e.get("kind") == SCHED_SOLO else 0
        if tier == 0:
            return (prank, solo, 0, last, idx)
        return (prank, solo, tier, "", idx)

    entries = [e for _i, e in sorted(enumerate(entries), key=_pkey)]
    return entries, skipped


def refresh_wait_candidates(cfg: dict, now: Optional[float] = None,
                            tag_ids: Optional[List[str]] = None,
                            check_states: Optional[dict] = None,
                            cycle_meta: Optional[dict] = None,
                            only_ids=None,
                            include_future_days: bool = False) -> List[dict]:
    """当天稍后到刷新点、到点后会自动变为可执行的任务（v1.10.25）。

    只在「没有任何可执行任务」且仍希望等待时使用：可执行列表为空但存在这类
    任务时，队列原地等待最近刷新点到点再重新评估执行（不提示失败、不退出）。
    默认只统计今天尚未到达的刷新点（今天 hh:mm）；下一次刷新在明天的（今天已跑完）
    不算，避免把队列挂到第二天。include_future_days=True 时允许跨日刷新点
    （--force-queue 强制等待模式用；实际由 07:20 定时强制暂停截断）。
    v1.10.33：刷新点不早于「下一次定时强制暂停」的任务不进入等待（等不到，
    按前一天周期由下一轮队列执行；例如 07:20 强制暂停下的 08:00 刷新任务）。

    返回 [{item_id, name, kind, refresh_time, next_ts}]，按 next_ts 升序（同时间
    保持任务顺序）。
    """
    q = queue_cfg(cfg)
    st = load_queue_state()
    now = time.time() if now is None else now
    settings = q["settings"]
    pause_ts = next_force_pause_ts(settings, now)
    want = [t for t in (tag_ids or []) if isinstance(t, str) and t]
    only = {str(x) for x in (only_ids or []) if str(x or "").strip()}
    checks = check_states or {}
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    out: List[dict] = []
    for it in q["items"]:
        iid = str(it.get("id") or "")
        if not iid or not it.get("enabled", True):
            continue
        if only and iid not in only:
            continue
        prog_name = str(it.get("program") or "").strip()
        prog = resolve_program_ref(cfg, prog_name) if prog_name else None
        if prog_name and prog is None:
            continue
        path = (str(it.get("path") or "").strip()
                or str((prog or {}).get("path") or "").strip())
        if not path:
            continue
        if want and not all(t in (it.get("tags") or []) for t in want):
            continue
        ist = item_state(st, iid)
        rt = item_refresh_time(it, settings)
        rp = latest_refresh_point(now, rt)
        cycle_mode = cycle_meta is not None
        if cycle_mode:
            meta = (cycle_meta or {}).get(iid) or {}
            if str(meta.get("source") or "") == "log":
                match_ts = float(meta.get("match_ts") or 0.0)
                done = match_ts >= rp
                last_s = parse_time(ist.get("last_success", ""))
                last_f = parse_time(ist.get("last_failure", ""))
                executed = max([t for t in (last_s, last_f) if t is not None],
                               default=0.0) >= rp
                if not done and not executed:
                    continue      # 当前周期未完成且未执行过 → 会被直接执行，不等待
            else:
                ok, reason = judge_executable({**it, "path": path}, ist, settings, now)
                if ok:
                    continue
                if not (reason.startswith("本周期已完成")
                        or reason.startswith("本周期已执行过")):
                    continue
        else:
            ok, reason = judge_executable({**it, "path": path}, ist, settings, now)
            if ok:
                continue
            if not (reason.startswith("本周期已完成")
                    or reason.startswith("本周期已执行过")):
                continue        # 停用/无路径之外的其他不可执行原因不等待
        nxt = next_refresh_point(now, rt)
        if pause_ts is not None and nxt >= pause_ts:
            continue        # 刷新点到点前就会被定时强制暂停，等不到 → 不等待
        if not include_future_days and time.strftime("%Y-%m-%d", time.localtime(nxt)) != today:
            continue        # 今天的刷新点已过（下一次是明天）→ 不等待
        check_failed = _check_failed_for(checks, it, prog_name, prog)
        if (not cycle_mode and check_failed
                and reason.startswith("本周期已执行过")
                and ist.get("extra_retry_date") != today):
            continue        # 已被「日志检查未完成补跑一次」覆盖，不应等待
        out.append({
            "item_id": iid,
            "name": it.get("name") or os.path.basename(path) or "未命名任务",
            "kind": item_sched_kind(it.get("tags") or [], q["tags"]),
            "refresh_time": rt,
            "next_ts": nxt,
        })
    out.sort(key=lambda w: w["next_ts"])
    return out


def auto_rerun_item_ids(cfg: dict, entries: list,
                        failed_games: list) -> List[str]:
    """从一轮的已执行任务里找出「日志检查未完成」的队列任务 id（v1.10.25）。

    仅针对本轮实际执行过的条目（有开始时间或尝试次数，排除未执行/跳过），
    按任务名 / 关联程序名 / 程序库条目名匹配日志检查失败列表（同
    `_check_failed_for` 规则）。保持本轮执行顺序、去重。
    """
    failed = {str(n).strip() for n in (failed_games or []) if str(n).strip()}
    if not failed:
        return []
    checks = {n: "failed" for n in failed}
    q = queue_cfg(cfg)
    items = {str(it.get("id") or ""): it for it in q["items"]}
    out: List[str] = []
    for e in (entries or []):
        if not isinstance(e, dict):
            continue
        if e.get("status") not in ("done", "failed", "timeout"):
            continue
        if str(e.get("detail") or "").startswith("未执行"):
            continue
        if not (str(e.get("started_at") or "").strip()
                or e.get("attempt") or e.get("elapsed_sec")):
            continue
        if e.get("no_retry"):
            continue
        iid = str(e.get("item_id") or "")
        if not iid or iid in out:
            continue
        it = items.get(iid)
        if it is None:
            continue
        prog_name = str(it.get("program") or e.get("program") or "").strip()
        prog = resolve_program_ref(cfg, prog_name) if prog_name else None
        if _check_failed_for(checks, it, prog_name, prog):
            out.append(iid)
    return out


def auto_rerun_item_ids_cycle(cfg: dict, entries: list,
                              cycle_meta: dict) -> List[str]:
    """按当周期日志检查结果，从本轮已执行任务里找出仍未完成的 item_id（v1.10.26）。

    - 能对应日志项目的任务：看 cycle_meta.match_ts 是否 >= 刷新点（未命中即未完成）；
    - 对应不到日志项目的任务：本轮状态为 failed / timeout 视为未完成；
    只统计本轮实际执行过的条目（排除未执行/跳过），保持执行顺序、去重。
    """
    q = queue_cfg(cfg)
    items = {str(it.get("id") or ""): it for it in q["items"]}
    meta_map = cycle_meta if isinstance(cycle_meta, dict) else {}
    out: List[str] = []
    for e in (entries or []):
        if not isinstance(e, dict):
            continue
        if e.get("status") not in ("done", "failed", "timeout"):
            continue
        if str(e.get("detail") or "").startswith("未执行"):
            continue
        if not (str(e.get("started_at") or "").strip()
                or e.get("attempt") or e.get("elapsed_sec")):
            continue
        if e.get("no_retry"):
            continue
        iid = str(e.get("item_id") or "")
        if not iid or iid in out or iid not in items:
            continue
        meta = meta_map.get(iid) or {}
        if str(meta.get("source") or "") == "log":
            rp = float(meta.get("rp") or 0.0)
            if float(meta.get("match_ts") or 0.0) < rp:
                out.append(iid)
        elif e.get("status") in ("failed", "timeout"):
            out.append(iid)
    return out


# ==================== 智能编排预览（v1.10.11） ====================

def entry_game_key(e: dict) -> str:
    """任务「对应的游戏」标识（后台并发去重用）。

    1. 条目预计算的 game_key 优先（v1.10.20）：游戏进程是模拟器的任务 → 按 MuMu
       设备分组 `mumu:<多开号>`（0=设备1；读不到多开号按默认 0 号设备），同一台
       模拟器设备上的游戏视为同一游戏 → 一次只跑 1 个；不同设备可并发。
    2. 否则（PC 游戏 / 无设备信息）沿用 v1.10.15 规则：关联的程序库条目名
       （program）优先，未关联取任务名（name）；小写去空白。
    """
    gk = str((e or {}).get("game_key") or "").strip()
    if gk:
        return gk.lower()
    p = str((e or {}).get("program") or "").strip()
    if p:
        return p.lower()
    return str((e or {}).get("name") or "").strip().lower()


def compute_game_key(entry: dict) -> str:
    """按条目算并发分组键（v1.10.20）：模拟器游戏 → `mumu:<多开号>`（读不到按 0）；
    PC 游戏 / 非模拟器 → ""（交给 entry_game_key 的 program/name 回退）。"""
    names = parse_proc_names(entry.get("game_process"))
    if not names:
        return ""
    try:
        import automation as _auto
        if not any(_auto.is_emulator_process(n) for n in names):
            return ""
        idx = _auto.mumu_device_index(str(entry.get("path") or ""),
                                      str(entry.get("args") or ""), default=0)
        return "mumu:%d" % int(idx)
    except Exception:
        return ""


def simulate_schedule(entries: List[dict], settings: dict,
                      elapsed_of=None) -> List[dict]:
    """按 QueueRunner._fill 的真实调度规则模拟启动顺序（离散事件推演）。

    entries：build_execution_plan 产出的可执行项（保持手动顺序）；
    elapsed_of(entry) -> float：该任务的预估运行秒数（默认用 timeout 上限）；
    返回启动序列：[{seq, name, kind, start_sec, est_sec, note}]，start_sec 为相对
    队列启动的时刻（秒）；前台配对门控（后台先起、延迟 bg_delay_sec 再起前台）、
    后台结束等前台结束再起下一个后台、无前台时同设备（同游戏）后台串行/不同设备并发、
    并发上限都与实际执行一致。
    """
    settings = settings or {}
    try:
        _cc = int(_to_number(settings.get("concurrency"), 2) or 2)
    except (TypeError, ValueError):
        _cc = 2
    concurrency = max(1, min(2, _cc))
    try:
        _bd = int(_to_number(settings.get("bg_delay_sec"),
                             DEFAULT_SETTINGS["bg_delay_sec"]) or 0)
    except (TypeError, ValueError):
        _bd = DEFAULT_SETTINGS["bg_delay_sec"]
    bg_delay = max(0, _bd)
    pending = [dict(e) for e in (entries or [])]
    running: List[dict] = []          # {kind, name, finish_at}
    order: List[dict] = []
    t = 0.0
    gate_until = 0.0
    gate_armed = False

    def pop_kind(kind: str) -> Optional[dict]:
        for i, e in enumerate(pending):
            if e.get("kind") == kind:
                return pending.pop(i)
        return None

    def has_kind(kind: str) -> bool:
        return any(e.get("kind") == kind for e in pending)

    while pending or running:
        # —— 复刻 _fill 的启动决策（v1.10.15 规则，与真实执行保持一致）——
        while pending and len(running) < concurrency:
            if any(r["kind"] == SCHED_SOLO for r in running):
                break   # 单独运行独占：不启动任何其他任务
            if pending[0].get("kind") == SCHED_SOLO:
                if running:
                    break   # 独占轮到队首：等其他全部结束
                e = pop_kind(SCHED_SOLO)
                if e is not None:
                    _sim_start(order, running, e, t, elapsed_of,
                               "单独运行（独占，结束后才跑其他）")
                continue
            fg_running = any(r["kind"] == SCHED_FG for r in running)
            bg_running = any(r["kind"] == SCHED_BG for r in running)
            has_fg = has_kind(SCHED_FG)
            has_bg = has_kind(SCHED_BG)
            if not has_fg:
                gate_armed = False
            # 1) 后台优先：没有后台在跑时先起后台；有前台在跑则等前台结束
            if has_bg and not bg_running:
                if fg_running:
                    break
                e = pop_kind(SCHED_BG)
                if e is not None:
                    note = ("后台先起；等程序与游戏进程拉起后起前台"
                            "（至少 %d 秒）" % bg_delay
                            if (has_fg and not gate_armed) else "后台补位")
                    _sim_start(order, running, e, t, elapsed_of, note)
                    if has_fg and not gate_armed:
                        gate_until = t + bg_delay
                        gate_armed = True
                    continue
            # 2) 前台：过了门控才起；前台结束立刻接下一个
            if has_fg and not fg_running:
                if t < gate_until:
                    break
                e = pop_kind(SCHED_FG)
                if e is not None:
                    _sim_start(order, running, e, t, elapsed_of,
                               "前台（同时最多 1 个）")
                    gate_armed = False
                continue
            # 3) 前台已全部处理完：后台按对应游戏判定并发
            if has_bg and not has_fg and not fg_running:
                running_games = {r.get("game") for r in running
                                 if r["kind"] == SCHED_BG}
                e = None
                for cand in pending:
                    if (cand.get("kind") == SCHED_BG
                            and entry_game_key(cand) not in running_games):
                        e = cand
                        break
                if e is None:
                    break
                pending.remove(e)
                _sim_start(order, running, e, t, elapsed_of,
                           "后台并发（不同设备/游戏）" if running else "后台")
                continue
            break
        # —— 推进时间：取最近的「预计完成」或「前台门控解除」事件点 ——
        if running:
            cands = [r["finish_at"] for r in running]
            if (has_kind(SCHED_FG)
                    and not any(r["kind"] == SCHED_FG for r in running)
                    and gate_until > t):
                cands.append(gate_until)
            t = min(cands)
            running = [r for r in running if r["finish_at"] > t]
        elif pending:
            break   # 决策卡住（不该发生，防御）
    return order


def _sim_start(order: List[dict], running: List[dict], entry: dict,
               now: float, elapsed_of, note: str) -> None:
    try:
        est = max(1.0, float(elapsed_of(entry))) if elapsed_of else max(
            1.0, float(entry.get("timeout_min") or 0) * 60.0)
    except (TypeError, ValueError):
        est = 1.0
    order.append({
        "seq": len(order) + 1,
        "name": str(entry.get("name") or ""),
        "kind": str(entry.get("kind") or SCHED_BG),
        "priority_txt": str(entry.get("priority_txt") or ""),
        "start_sec": round(now, 1),
        "est_sec": round(est, 1),
        "note": note,
    })
    running.append({"kind": entry.get("kind") or SCHED_BG,
                    "name": entry.get("name") or "",
                    "game": entry_game_key(entry),
                    "finish_at": now + est})


# ==================== 队列日志 ====================

class _QueueLogger:
    """调度日志：queue_logs/queue-YYYY-MM-DD.log，逐行追加、即写即刷。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sink = None

    def set_sink(self, fn) -> None:
        self._sink = fn

    def log_dir(self) -> str:
        return os.path.join(core.cache_dir(), "queue_logs")

    def today_file(self) -> str:
        return os.path.join(self.log_dir(), "queue-%s.log" % time.strftime("%Y-%m-%d"))

    def write(self, msg: str, level: str = "INFO") -> str:
        line = "[%s] [%s] %s" % (time.strftime(TIME_FMT), level, msg)
        try:
            os.makedirs(self.log_dir(), exist_ok=True)
            with self._lock:
                with open(self.today_file(), "a", encoding="utf-8", errors="replace") as f:
                    f.write(line + "\n")
        except OSError:
            pass
        if self._sink:
            try:
                self._sink(line)
            except Exception:
                pass
        return line

    def cleanup(self, keep_days: int = LOG_KEEP_DAYS) -> int:
        removed = 0
        try:
            names = os.listdir(self.log_dir())
        except OSError:
            return 0
        for n in names:
            if not n.startswith("queue-") or not n.endswith(".log"):
                continue
            p = os.path.join(self.log_dir(), n)
            try:
                if (time.time() - os.path.getmtime(p)) > keep_days * 86400:
                    os.remove(p)
                    removed += 1
            except OSError:
                pass
        return removed


log = _QueueLogger()


# ==================== 调度器 ====================

CREATE_NO_WINDOW = 0x08000000
SW_SHOW = 5                      # ShowWindow：显示并激活
SW_RESTORE = 9                   # ShowWindow：从最小化恢复


def split_args(text) -> List[str]:
    """拆分 Windows 命令行参数：保留路径反斜杠，剥掉成对包裹的引号。

    shlex.split(posix=False) 会保留引号本身，subprocess 拼命令行时会转义成内嵌
    引号，导致子进程收到的 argv 里多出一对引号；这里逐项去掉引号首尾。
    """
    if not text or not str(text).strip():
        return []
    try:
        parts = shlex.split(str(text), posix=False)
    except ValueError:
        parts = str(text).split()
    out: List[str] = []
    for p in parts:
        if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"'):
            p = p[1:-1]
        out.append(p)
    return out


def kill_tree(pid: int) -> None:
    """强杀进程树（taskkill /T /F）。"""
    if not pid or pid <= 0:
        return
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                       creationflags=CREATE_NO_WINDOW,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=15)
    except Exception:
        pass


def _process_snapshot() -> list:
    """系统进程快照：[(pid, ppid, exe_lower)]；非 Windows / 失败返回 []。"""
    out = []
    if os.name != "nt":
        return out
    try:
        import ctypes
        TH32CS_SNAPPROCESS = 0x2

        class PE32(ctypes.Structure):
            _fields_ = [("dwSize", ctypes.c_ulong),
                        ("cntUsage", ctypes.c_ulong),
                        ("th32ProcessID", ctypes.c_ulong),
                        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                        ("th32ModuleID", ctypes.c_ulong),
                        ("cntThreads", ctypes.c_ulong),
                        ("th32ParentProcessID", ctypes.c_ulong),
                        ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", ctypes.c_ulong),
                        ("szExeFile", ctypes.c_wchar * 260)]

        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap:
            return out
        try:
            pe = PE32()
            pe.dwSize = ctypes.sizeof(PE32)
            ok = k32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(pe))
            while ok:
                out.append((int(pe.th32ProcessID), int(pe.th32ParentProcessID),
                            str(pe.szExeFile or "").lower()))
                ok = k32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(pe))
        finally:
            k32.CloseHandle(ctypes.c_void_p(snap))
    except Exception:
        pass
    return out


def _pids_with_descendants(root_pids) -> set:
    """root_pids 及其所有子孙进程 pid 集合（v1.10.16，任务快照；失败只返回自身）。"""
    roots = {int(p) for p in (root_pids or []) if p}
    if not roots:
        return roots
    out = set(roots)
    pairs = [(pid, ppid) for pid, ppid, _exe in _process_snapshot()]
    changed = True
    while changed:
        changed = False
        for pid, ppid in pairs:
            if ppid in out and pid not in out:
                out.add(pid)
                changed = True
    return out


def _proc_norm(name: str) -> str:
    n = str(name or "").strip().lower()
    if n.endswith(".exe"):
        n = n[:-4]
    return n


def parse_proc_names(raw) -> list:
    """把「游戏进程名」拆成进程名列表（v1.10.17：逗号/分号/顿号/空白分隔）。"""
    if isinstance(raw, (list, tuple)):
        parts = [str(x) for x in raw]
    else:
        txt = (str(raw or "").replace("，", ",").replace("；", ";")
               .replace("、", ",").replace(";", ","))
        parts = []
        for seg in txt.split(","):
            parts.extend(seg.split())
    out = []
    for p in parts:
        p = p.strip().strip('"').strip("'")
        if p and _proc_norm(p) not in {_proc_norm(x) for x in out}:
            out.append(p)
    return out


def _running_process_names() -> set:
    """当前运行进程名（归一化：小写、去 .exe）。"""
    return {_proc_norm(exe) for _pid, _ppid, exe in _process_snapshot() if exe}


def _is_proc_pattern(name: str) -> bool:
    """进程名是否含通配符或 re: 前缀（v1.10.51）。"""
    s = str(name or "").strip()
    return s.lower().startswith("re:") or any(ch in s for ch in "*?[")


def _proc_name_matches(pattern: str, exe: str) -> bool:
    """进程名匹配（v1.10.51）：精确名（可带/不带 .exe）· 通配符（* ? []）· re: 正则。

    匹配对象是归一化后的进程名（小写、去 .exe）：`re:` 后接正则用
    `re.search(..., IGNORECASE)`；含 `* ? [` 用 fnmatch 通配；其余等价精确比较。
    非法正则按不匹配处理（免得一个写错的模式让整条判定异常）。
    """
    pat = str(pattern or "").strip().strip('"').strip("'")
    ex = _proc_norm(exe)
    if not pat or not ex:
        return False
    if pat.lower().startswith("re:"):
        try:
            return bool(re.search(pat[3:].strip(), ex, re.IGNORECASE))
        except re.error:
            return False
    np = _proc_norm(pat)
    if any(ch in np for ch in "*?["):
        return fnmatch.fnmatchcase(ex, np)
    return ex == np


def _resolve_proc_targets(names) -> list:
    """把进程名列表里的通配/正则解析成当前真实在运行的 exe 名；精确名原样保留。

    结束进程（taskkill）与前台窗口匹配需要一个具体 exe 名，模式本身没法直接
    交给 taskkill；解析结果为空（模式没命中任何进程）时该模式被丢弃。
    """
    out: list = []
    cur = [exe for _pid, _ppid, exe in _process_snapshot() if exe]
    for p in (names or []):
        s = str(p or "").strip()
        if not s:
            continue
        if _is_proc_pattern(s):
            for exe in cur:
                if _proc_name_matches(s, exe) and _proc_norm(exe) not in {
                        _proc_norm(x) for x in out}:
                    out.append(exe)
        elif _proc_norm(s) not in {_proc_norm(x) for x in out}:
            out.append(s)
    return out


def _any_process_running(names) -> bool:
    """给定进程名（可带/不带 .exe、通配符或 re: 正则）是否有在运行（v1.10.17）。"""
    pats = [n for n in (names or []) if str(n or "").strip()]
    if not pats:
        return False
    cur = _running_process_names()
    for p in pats:
        if _is_proc_pattern(p):
            if any(_proc_name_matches(p, exe) for exe in cur):
                return True
        elif _proc_norm(p) in cur:
            return True
    return False


def _is_emulator_proc_name(name: str) -> bool:
    """游戏进程名是否属于模拟器（多开共用同名，不能按名字关闭/判定退出）。"""
    try:
        import automation
        return bool(automation.is_emulator_process(name))
    except Exception:
        low = str(name or "").lower()
        return any(k in low for k in (
            "mumu", "nemu", "nxdevice", "ldplayer", "dnplayer", "ldbox", "nox",
            "bluestacks", "hd-player", "hdplayer", "memu", "txgameassistant",
            "aow_exe", "emulator", "leidian", "xiaoyao"))


_MUMU_STATE_TTL = 2.0        # 设备就绪状态查询节流（秒）
MUMU_ADB_PORT_BASE = 16384    # MuMu 多开 adb 端口：16384 + 32 × 多开号（v1.10.31）
MUMU_ADB_PORT_STEP = 32
EMU_START_WAIT_MAX = 120.0    # 模拟器后台冷启动串行等待上限（秒）


def _emu_port_open(index: int, timeout: float = 0.25) -> bool:
    """探测 MuMu 指定多开号的 adb 端口是否已监听（v1.10.31）。

    用轻量 TCP 连接代替反复起 MuMuManager 子进程：后台任务运行/启动期间每 2 秒
    起一次 `MuMuManager info` 会与 MFAAvalonia 自己启动模拟器时的 MuMuManager
    调用并发冲突（实测双开冷启动时 MuMuManager version 卡死，模拟器起不来）。"""
    port = MUMU_ADB_PORT_BASE + MUMU_ADB_PORT_STEP * int(index)
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _emu_target_of_entry(entry: dict):
    """任务对应的 MuMu 多开设备 (MuMuManager.exe, 多开号) | None（v1.10.28）。

    只有「游戏进程是模拟器、且能从 M9A 实例配置严格读到目标和多开号」时才返回；
    读不到返回 None（调用方回退到按进程名判定，不用默认 0 号设备猜）。
    """
    names = parse_proc_names((entry or {}).get("game_process"))
    if not names or not any(_is_emulator_proc_name(n) for n in names):
        return None
    try:
        import automation as _auto
        t = _auto.mumu_target_for_program(str(entry.get("path") or ""),
                                          str(entry.get("args") or ""))
        if t:
            return (str(t[0]), int(t[1]))
    except Exception:
        pass
    return None


def _emu_device_flags(target) -> Tuple[Optional[bool], Optional[bool]]:
    """返回 (设备是否在运行, 设备是否已就绪)；读不到 -> (None, None)。

    v1.10.31：改为探测该多开号的 adb 端口（16384 + 32 × index），不再每次调用
    MuMuManager.exe info——避免与 MFAAvalonia 启动模拟器时的 MuMuManager 调用并发冲突。
    """
    if not target:
        return None, None
    try:
        idx = int(target[1])
    except (TypeError, ValueError, IndexError):
        return None, None
    try:
        ok = bool(_emu_port_open(idx))
        return ok, ok
    except Exception:
        return None, None


def kill_game_names(names) -> list:
    """按进程名强制结束游戏进程（v1.10.19 任务结束后关闭游戏用）。"""
    try:
        import automation
        return list(automation.kill_by_names(names) or [])
    except Exception:
        return []


def _top_windows() -> list:
    """当前所有可见的顶层无 owner 窗口：[(hwnd, pid)]（v1.10.18 强制前台用）。"""
    out = []
    if os.name != "nt":
        return out
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetWindow.argtypes = [wintypes.HWND, ctypes.c_uint]
        user32.GetWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                     ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd, _lparam):
            try:
                if user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, 4):  # GW_OWNER=4
                    pid = wintypes.DWORD(0)
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    out.append((int(hwnd or 0), int(pid.value)))
            except Exception:
                pass
            return True

        user32.EnumWindows(EnumProc(_cb), 0)
    except Exception:
        pass
    return out


# v1.10.56：重复运行弹窗自动关闭（拦截残留实例后仍出现的模态框）
# v1.10.57：移除过宽的「已启动」，并增加正常提示排除词，防止误关 MFA
# 「启动时间较长，尚未打开窗口」等无害启动提示。
POPUP_KEYWORDS = (
    "请勿执行两次", "请勿重复", "重复运行", "重复执行", "已在运行", "已经运行",
    "不要重复", "请勿再次", "只能运行一个", "单实例",
    "already running", "do not run", "running twice", "multiple instance",
)
POPUP_EXCLUDE_KEYWORDS = (
    "启动时间较长", "尚未打开窗口", "等待主窗口显示",
)

def _running_exe_paths(want_names=None) -> dict:
    """运行中进程的完整 exe 路径映射：{小写完整路径: [pid, ...]}。

    _process_snapshot() 只有 exe 文件名，无法区分不同目录下同名的
    MFAAvalonia.exe；启动前重复实例拦截需要按完整路径精确比对。
    """
    out: dict = {}
    if os.name != "nt":
        return out
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        want = {_proc_norm(x) for x in (want_names or []) if x}
        for pid, _ppid, exe in _process_snapshot():
            if want and exe not in want:
                continue
            h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                continue
            try:
                buf = ctypes.create_unicode_buffer(32768)
                size = wintypes.DWORD(len(buf))
                if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    full = os.path.normcase(os.path.normpath(str(buf.value or "")))
                    out.setdefault(full, []).append(pid)
            finally:
                k32.CloseHandle(h)
    except Exception:
        pass
    return out


def _popup_text_of(hwnd) -> str:
    """读窗口标题 + 子控件文本（MessageBox 正文在静态控件里）。"""
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _text(h):
            n = int(user32.GetWindowTextLengthW(h) or 0)
            b = ctypes.create_unicode_buffer(min(n + 1, 2048))
            if n > 0:
                user32.GetWindowTextW(h, b, len(b))
            return str(b.value or "")

        parts = [_text(hwnd)]
        cls = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls, len(cls))

        def _child(ch, _lp):
            try:
                t = _text(ch)
                if t:
                    parts.append(t)
            except Exception:
                pass
            return True

        user32.EnumChildWindows(hwnd, EnumProc(_child), 0)
        return cls.value + " | " + " | ".join(parts)
    except Exception:
        return ""


def _find_popup_window(pid_set, skip_hwnds=None) -> tuple:
    """在给定进程集合的可见顶层窗口里找「重复运行」弹窗。

    返回 (hwnd, 窗口描述) 或 (0, "")；限定 pid_set 避免误关系统或其他程序弹窗。
    """
    if os.name != "nt" or not pid_set:
        return 0, ""
    try:
        for hwnd, pid in _top_windows():
            if pid not in pid_set or (skip_hwnds and hwnd in skip_hwnds):
                continue
            txt = _popup_text_of(hwnd)
            low = txt.lower()
            if any(x.lower() in low for x in POPUP_EXCLUDE_KEYWORDS):
                continue
            if any(k.lower() in low for k in POPUP_KEYWORDS):
                return int(hwnd), txt[:160]
    except Exception:
        pass
    return 0, ""


def _post_popup_close(hwnd, again: bool = False) -> None:
    """先发 WM_CLOSE，仍未关闭则补发 WM_COMMAND(IDOK)。"""
    if os.name != "nt" or not hwnd:
        return
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                        wintypes.WPARAM, wintypes.LPARAM]
        if again:
            user32.PostMessageW(hwnd, 0x0111, 1, 0)  # WM_COMMAND / IDOK
        else:
            user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
    except Exception:
        pass


def _fg_window_pid() -> int:
    """当前前台窗口所属 pid；没有/失败返回 0。"""
    if os.name != "nt":
        return 0
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                     ctypes.POINTER(wintypes.DWORD)]
        fg = user32.GetForegroundWindow()
        if not fg:
            return 0
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


class ForegroundResult(list):
    """置前结果（list 子类：仍是本次置前的 hwnd 列表，兼容旧调用）。

    v1.10.53：附带 detail 字段，供守卫判断「是否真的切过去了」并记录当前前台窗口：
      already   当前前台已是目标窗口（未动作）
      attempted 是否调用了置前 API
      ok        复查 GetForegroundWindow 是否命中目标进程（SetForegroundWindow
                失败是静默的，旧版不看返回值就写「已强制切到前台」）
      reason    未动作/失败原因
      fg_before / fg_after  {"hwnd","pid","exe","title"}
    """

    def __init__(self, items=(), detail=None):
        super().__init__(items or ())
        self.detail = dict(detail or {})


def _fg_info(snap=None) -> dict:
    """当前前台窗口 {"hwnd","pid","exe","title"}；取不到返回空字段。"""
    info = {"hwnd": 0, "pid": 0, "exe": "", "title": ""}
    if os.name != "nt":
        return info
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                     ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        fg = user32.GetForegroundWindow()
        if not fg:
            return info
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
        p = int(pid.value or 0)
        exe = ""
        if snap:
            exe = next((e for _p, _pp, e in snap if int(_p) == p), "")
        buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(fg, buf, 256)
        info.update({"hwnd": int(fg or 0), "pid": p, "exe": str(exe or ""),
                     "title": str(buf.value or "").strip()[:60]})
    except Exception:
        pass
    return info


def force_foreground_windows(proc_names, snapshot=None) -> list:
    """把属于给定进程名（如前台任务的游戏进程）的可见顶层窗口强制切到前台。

    - 当前前台窗口已属于目标进程 → 不做任何事（返回空列表，detail.already）；
    - 找不到目标窗口 / 非 Windows → 返回空列表（detail 写原因）；
    - 目标窗口最小化了先 SW_RESTORE，否则 SW_SHOW；再 BringWindowToTop +
      SetForegroundWindow（必要时 AttachThreadInput 绕过前台锁）；
    - v1.10.53：调用后复查 GetForegroundWindow 是否真的命中目标进程（SetForegroundWindow
      失败是静默的），把成功与否、切换前后前台窗口写进 detail；返回值只在确实切过去时
      含该 hwnd。返回对象是 ForegroundResult（list 子类），旧调用按列表照常可用。
    - v1.10.56：同时把目标窗口设为 HWND_TOPMOST 最顶层（detail 含 topmost_hwnd），
      防止挡路弹窗/其他窗口反复抢走焦点；任务结束由 clear_foreground_topmost 恢复。
    """
    want = [n for n in (proc_names or []) if str(n or "").strip()]
    if not want or os.name != "nt":
        return ForegroundResult([], {"attempted": False, "reason": "无目标进程或非 Windows"})
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                        ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                     ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD,
                                             wintypes.BOOL]
        k32.GetCurrentThreadId.restype = wintypes.DWORD
    except Exception:
        return ForegroundResult([], {"attempted": False, "reason": "Windows API 初始化失败"})
    snap = _process_snapshot() if snapshot is None else snapshot
    exe_of = {pid: _proc_norm(exe) for pid, _ppid, exe in snap}
    # v1.10.51：支持通配符 / re: 正则（把模式解析成当前命中的真实 exe 名）
    resolved = _resolve_proc_targets(want) if any(_is_proc_pattern(x) for x in want) else want
    want_norm = {_proc_norm(n) for n in resolved}
    tgt = [(h, p) for h, p in _top_windows() if exe_of.get(p, "") in want_norm]
    fg_before = _fg_info(snap)
    target_txt = ", ".join(sorted(x for x in want_norm if x))
    if not tgt:
        return ForegroundResult([], {"attempted": False, "reason": "未找到目标窗口",
                                     "target_exe": target_txt,
                                     "fg_before": fg_before, "fg_after": fg_before})
    tgt_pids = {p for _h, p in tgt}
    if fg_before.get("pid") and int(fg_before["pid"]) in tgt_pids:
        d = {"already": True, "ok": True, "target_exe": target_txt,
             "fg_before": fg_before, "fg_after": fg_before}
        fg_h = int(fg_before.get("hwnd") or 0)
        if fg_h:
            try:
                SWP_NOMOVE, SWP_NOSIZE, SWP_NOACTIVATE = 0x0002, 0x0001, 0x0010
                ok_tm = bool(user32.SetWindowPos(
                    fg_h, wintypes.HWND(-1), 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE))
                d["topmost"] = ok_tm
                if ok_tm:
                    d["topmost_hwnd"] = fg_h
            except Exception:
                d["topmost"] = False
        return ForegroundResult([], d)
    hwnd = tgt[0][0]
    detail = {"attempted": True, "ok": False, "target_exe": target_txt,
              "fg_before": fg_before, "fg_after": fg_before}
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        else:
            user32.ShowWindow(hwnd, SW_SHOW)
        fg = int(fg_before.get("hwnd") or 0)
        cur_tid = int(k32.GetCurrentThreadId() or 0)
        fg_tid = 0
        if fg:
            try:
                fg_tid = int(user32.GetWindowThreadProcessId(fg, None) or 0)
            except Exception:
                fg_tid = 0
        attached = False
        if fg_tid and cur_tid and fg_tid != cur_tid:
            try:
                attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            except Exception:
                attached = False
        # v1.10.56：HWND_TOPMOST(-1) 强制置顶，仅任务执行期间保持，结束恢复
        try:
            SWP_NOMOVE, SWP_NOSIZE, SWP_SHOWWINDOW = 0x0002, 0x0001, 0x0040
            ok_tm = bool(user32.SetWindowPos(
                hwnd, wintypes.HWND(-1), 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW))
            detail["topmost"] = ok_tm
            if ok_tm:
                detail["topmost_hwnd"] = int(hwnd)
        except Exception:
            detail["topmost"] = False
        user32.BringWindowToTop(hwnd)
        detail["api_ok"] = bool(user32.SetForegroundWindow(hwnd))
        if attached:
            try:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
            except Exception:
                pass
    except Exception as e:
        detail["reason"] = "置前 API 异常：%s" % e
        detail["fg_after"] = _fg_info(snap)
        return ForegroundResult([], detail)
    # 复查：SetForegroundWindow 的返回值不可靠，直接看 GetForegroundWindow 落在谁头上
    fg_after = _fg_info(snap)
    ok = (int(fg_after.get("pid") or 0) in tgt_pids
          or int(fg_after.get("hwnd") or 0) == int(hwnd))
    if not ok:
        for _ in range(3):
            time.sleep(0.03)
            fg_after = _fg_info(snap)
            if (int(fg_after.get("pid") or 0) in tgt_pids
                    or int(fg_after.get("hwnd") or 0) == int(hwnd)):
                ok = True
                break
    detail["ok"] = bool(ok)
    detail["fg_after"] = fg_after
    if not ok:
        detail["reason"] = ("SetForegroundWindow 返回失败"
                            if not detail.get("api_ok")
                            else "SetForegroundWindow 已调用但前台未切换")
    return ForegroundResult([int(hwnd)] if ok else [], detail)


def clear_foreground_topmost(hwnds=None, proc_names=None) -> list:
    """v1.10.56：恢复此前置顶的前台游戏窗口（HWND_NOTOPMOST=-2）。

    只处理当前确实带 WS_EX_TOPMOST 的窗口；进程已退出/句柄失效时静默跳过。
    """
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                        ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
    except Exception:
        return []
    targets = {int(h) for h in (hwnds or []) if h}
    if proc_names:
        snap = _process_snapshot()
        exe_of = {pid: _proc_norm(exe) for pid, _ppid, exe in snap}
        resolved = _resolve_proc_targets(proc_names) if any(
            _is_proc_pattern(x) for x in proc_names) else proc_names
        want = {_proc_norm(n) for n in resolved}
        for h, p in _top_windows():
            if exe_of.get(p, "") in want:
                targets.add(int(h))
    out = []
    GWL_EXSTYLE, WS_EX_TOPMOST = -20, 0x0008
    SWP_NOMOVE, SWP_NOSIZE, SWP_NOACTIVATE = 0x0002, 0x0001, 0x0010
    for hwnd in targets:
        try:
            style = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE) or 0)
            if not (style & WS_EX_TOPMOST):
                continue
            if user32.SetWindowPos(hwnd, wintypes.HWND(-2), 0, 0, 0, 0,
                                   SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE):
                out.append(hwnd)
        except Exception:
            pass
    return out


def _default_spawn(entry: dict):
    """启动任务进程（返回 Popen 风格对象：有 pid / poll() / wait()）。

    不隐藏窗口、也不最小化启动：任务程序弹自己的独立窗口（v1.10.18 起不再对
    后台任务做最小化——最小化会使部分程序执行异常；焦点由「前台游戏强制前台」守卫处理）。
    """
    path = os.path.expandvars(os.path.expanduser(str(entry.get("path") or "")))
    if not path:
        raise ValueError("未填写程序路径")
    args = split_args(entry.get("args") or "")
    typ = entry.get("type") or "exe"
    if typ == "py":
        # v1.10.11：引用程序库条目时优先用条目上配置的解释器
        interp = str(entry.get("interpreter") or "").strip()
        if not interp:
            interp = shutil.which("python") or shutil.which("py")
        if interp is None and not getattr(sys, "frozen", False):
            interp = sys.executable      # 仅源码模式可用当前解释器；打包后 sys.executable 是主程序自身
        if not interp:
            raise ValueError("找不到 python.exe：Python 脚本任务需要 PATH 里有 python，或改用 exe 类型并指定完整解释器路径")
        cmd = [interp, path] + args
    elif typ == "bat":
        cmd = ["cmd.exe", "/c", path] + args
    else:
        # .lnk 快捷方式先解析出目标程序：直接 Popen .lnk 会报 WinError 193
        if str(path).lower().endswith(".lnk"):
            target = shortcut.resolve_shortcut(path)
            if not target:
                raise ValueError(f"无法解析快捷方式（目标不存在或文件损坏）：{path}")
            path = target
        cmd = [path] + args
    wd = os.path.expandvars(os.path.expanduser(str(entry.get("workdir") or "").strip()))
    if not (wd and os.path.isdir(wd)):
        d = os.path.dirname(path)
        wd = d if d and os.path.isdir(d) else ""
    # v1.10.44：任务输出重定向到临时文件——成功即删，失败 / 超时 / 被停止时
    # 只读末尾若干行写进调度日志（见 read_output_tail / _on_failure）。
    tail_path, tail_fh = _tail_file_new()
    kw = {"stdout": tail_fh, "stderr": subprocess.STDOUT} if tail_fh is not None else {}
    try:
        proc = subprocess.Popen(cmd, cwd=wd or None, **kw)
    except Exception as e:
        if tail_fh is not None:
            try:
                tail_fh.close()
            except Exception:
                pass
            try:
                if tail_path:
                    os.remove(tail_path)
            except OSError:
                pass
        # v1.10.54：启动错误说清是「程序不存在 / 权限被拒 / 其它 OSError」
        if isinstance(e, FileNotFoundError):
            raise ValueError("程序不存在：%s" % (cmd[0] if cmd else path)) from None
        if isinstance(e, PermissionError):
            raise ValueError("启动被拒绝（权限不足或被安全软件拦截）：%s" % path) from e
        if isinstance(e, OSError):
            raise ValueError("启动失败（%s）：%s" % (e, path)) from e
        raise
    if tail_fh is not None:
        proc._dc_tail_path = tail_path
        proc._dc_tail_file = tail_fh
    return proc


TAIL_LINES = 20                 # 失败任务保留的输出末尾行数（v1.10.44）
TAIL_CHARS = 2000               # 保留的输出末尾最大字符数
TAIL_READ_BYTES = 64 * 1024     # 最多回读临时文件末尾多少字节


def _tail_file_new():
    """创建失败输出采集用的临时文件；创建失败返回 ("", None)，不影响任务启动。"""
    try:
        import tempfile
        fd, path = tempfile.mkstemp(prefix="dc_task_", suffix=".out")
        return path, os.fdopen(fd, "wb")
    except OSError:
        return "", None


def read_output_tail(proc, lines: int = TAIL_LINES, max_chars: int = TAIL_CHARS) -> str:
    """取任务输出末尾若干行（只在失败 / 超时 / 被停止时调用，成功任务不保留）。"""
    path = getattr(proc, "_dc_tail_path", "") if proc is not None else ""
    if not path:
        return ""
    try:
        if not os.path.exists(path) or os.path.getsize(path) <= 0:
            return ""
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - TAIL_READ_BYTES))
            raw = f.read(TAIL_READ_BYTES)
    except OSError:
        return ""
    if not raw:
        return ""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        # 中文 Windows 控制台程序多数输出 GBK
        text = raw.decode("gbk", "replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n\x00")
    if not text.strip():
        return ""
    out = "\n".join(text.split("\n")[-max(1, int(lines)):])
    if len(out) > max_chars:
        out = out[-max_chars:]
    return out


def cleanup_output_tail(proc) -> None:
    """关闭并删除临时输出文件（成功与失败都清理，不占磁盘）。"""
    if proc is None:
        return
    fh = getattr(proc, "_dc_tail_file", None)
    path = getattr(proc, "_dc_tail_path", "") or ""
    if fh is not None:
        try:
            fh.close()
        except Exception:
            pass
    if path:
        try:
            os.remove(path)
        except OSError:
            pass
    try:
        proc._dc_tail_file = None
        proc._dc_tail_path = ""
    except Exception:
        pass


# ==================== 智能看护辅助（v1.10.53） ====================

def _read_tail_text(path: str, max_bytes: int = TAIL_READ_BYTES) -> str:
    """读取输出临时文件末尾并解码（UTF-8 失败回退 GBK），失败返回空串。"""
    try:
        if not path or not os.path.exists(path):
            return ""
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - int(max_bytes)))
            raw = f.read()
    except OSError:
        return ""
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gbk", "replace")


def _read_range_text(path: str, start: int, end: int,
                     max_bytes: int = 2 * 1024 * 1024) -> str:
    """只读日志文件的 [start, end) 增量（上限 max_bytes），UTF-8 失败回退 GBK。"""
    try:
        start = max(0, int(start))
        end = min(int(end), start + int(max_bytes))
        if end <= start:
            return ""
        with open(path, "rb") as f:
            f.seek(start)
            raw = f.read(end - start)
    except OSError:
        return ""
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gbk", "replace")


def scan_fail_output(text: str):
    """在任务输出里找失败标记：返回 (命中片段, 是否强信号) | None。"""
    if not text:
        return None
    m = _FAIL_STRONG_RE.search(text)
    if m:
        return (str(m.group(0))[:40], True)
    m = _FAIL_SOFT_RE.search(text)
    if m:
        return (str(m.group(0))[:40], False)
    return None


# ---- v1.10.56：日志行归一化与连续重复检测 ----
_LOG_TS_RE = re.compile(
    r"^\[?\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?\]?\s*"
    r"|^\[?\d{2}-\d{2}(?:-\d{2})?[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?\]?\s*")
_LOG_PID_RE = re.compile(r"\[(?:Px|Tx)\d+\]")
_LOG_NUM_RE = re.compile(r"(?<![A-Za-z0-9_])\d+(?:\.\d+)?(?![A-Za-z0-9_])")


def _norm_log_line(line: str) -> str:
    """归一化日志行：去时间戳、Px/Tx 线程号与纯数字，保留文本骨架。"""
    s = str(line or "").strip()
    if not s:
        return ""
    s = _LOG_TS_RE.sub("", s, count=1)
    s = _LOG_PID_RE.sub("", s)
    s = _LOG_NUM_RE.sub("#", s)
    return s.strip()[:REPEAT_NORM_MAX]


class _RepeatLineDetector:
    """连续相同日志行检测：归一化后连续 limit 行相同且持续 min_sec 才返回命中。

    v1.10.57：
    - 行数与时间双门槛，避免 MuMu 连接期数秒内刷出 50 行高频轮询被误杀；
    - 已知高频轮询行（REPEAT_POLL_PATTERNS）使用更高的 poll_limit，但持续
      卡死数分钟仍可检出（保留对 M9A get_display_id 卡死的识别能力）。
    - now 由调用方传入（与探测节拍一致）；省略时用 time.monotonic()。
    """

    def __init__(self, limit: int = DEFAULT_REPEAT_LINE_LIMIT,
                 min_sec: float = DEFAULT_REPEAT_MIN_SEC,
                 poll_limit: int = POLL_REPEAT_LINE_LIMIT):
        self.limit = max(0, int(limit or 0))
        self.min_sec = max(0.0, float(min_sec if min_sec is not None else 0.0))
        self.poll_limit = max(self.limit, int(poll_limit or self.limit))
        self.last = ""
        self.streak = 0
        self.since = None
        self.hit = ""

    def _reset(self) -> None:
        self.last = ""
        self.streak = 0
        self.since = None

    def feed(self, text: str, now=None):
        if self.limit <= 0 or not text:
            return None
        if now is None:
            now = time.monotonic()
        now = float(now)
        if self.since is not None and now < self.since:
            self.since = now      # 系统时钟回拨保护
        for line in str(text).splitlines():
            n = _norm_log_line(line)
            if not n:
                continue
            if n == self.last:
                self.streak += 1
            else:
                self.last = n
                self.streak = 1
                self.since = now
            if self.since is None:
                self.since = now
            is_poll = bool(_REPEAT_POLL_RE.search(n))
            need = self.poll_limit if is_poll else self.limit
            if self.streak >= need and (now - self.since) >= self.min_sec:
                self.hit = n
                return (n, self.streak)
        return None


def _task_auto_logs(entry: dict, limit: int = 6) -> list:
    """定位任务自身自动化日志（程序目录下 debug/logs/log 与顶层的 *.log）。"""
    path = os.path.expandvars(os.path.expanduser(str(entry.get("path") or "")))
    d = os.path.dirname(path)
    if not d or not os.path.isdir(d):
        return []
    found = []
    for sub in ("debug", "logs", "log", "."):
        folder = d if sub == "." else os.path.join(d, sub)
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for n in names:
            if not n.lower().endswith(".log"):
                continue
            fp = os.path.normpath(os.path.join(folder, n))
            if "_dc_tail" in fp.lower():
                continue
            try:
                st = os.stat(fp)
            except OSError:
                continue
            found.append((st.st_mtime, fp))
        if len(found) >= limit:
            break
    found.sort(reverse=True)
    return [fp for _m, fp in found[:limit]]


def _is_endfield_entry(entry: dict) -> bool:
    """任务是否对应终末地（ACE 反作弊在启动时装载内核驱动）。"""
    e = entry or {}
    txt = " ".join(str(e.get(k) or "") for k in (
        "name", "program", "path", "game_process", "args")).lower()
    return ("终末地" in txt) or ("endfield" in txt) or ("maaend" in txt)


def failshots_dir() -> str:
    """失败现场截屏目录：queue_logs/failshots/YYYY-MM-DD。"""
    return os.path.join(log.log_dir(), "failshots", time.strftime("%Y-%m-%d"))


def _safe_tag(name: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\s]+', "_", str(name or "").strip())
    return (s or "task")[:40]


def capture_failshot(entry: dict, now: Optional[float] = None):
    """截一张桌面图存到 failshots 目录：返回 (相对路径或"", 错误信息)。"""
    now = time.time() if now is None else now
    name = _safe_tag(str((entry or {}).get("name") or "task"))
    fn = "%s_%s_a%s.png" % (name, time.strftime("%H%M%S", time.localtime(now)),
                            int((entry or {}).get("attempt") or 0))
    path = os.path.join(failshots_dir(), fn)
    try:
        import sysprobe
        ok, err = sysprobe.capture_screen(path)
    except Exception as e:
        ok, err = False, str(e)
    if ok:
        return ("failshots/%s/%s" % (time.strftime("%Y-%m-%d", time.localtime(now)), fn)), ""
    return "", err or "不可用"


def cleanup_failshots(keep_days: int = FAILSHOT_KEEP_DAYS) -> int:
    """清理超过保留天数的失败现场目录（按日期目录 mtime 判断）。"""
    root = os.path.join(log.log_dir(), "failshots")
    removed = 0
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    now = time.time()
    for n in names:
        p = os.path.join(root, n)
        if not os.path.isdir(p):
            continue
        try:
            if now - os.path.getmtime(p) > keep_days * 86400:
                shutil.rmtree(p, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    return removed


def _session_probe():
    """桌面会话锁定/断开探测：返回 (locked, detail)。（测试可替换本函数）"""
    try:
        import sysprobe
        return sysprobe.session_state()
    except Exception as e:
        return False, "探针不可用：%s" % e


def _ace_status() -> dict:
    """ACE 反作弊驻留状态 {"running": [...], "details": {...}}。（测试可替换）"""
    try:
        import sysprobe
        return sysprobe.ace_state()
    except Exception:
        return {"running": [], "details": {}}


def _ace_try_stop() -> dict:
    """best-effort 停止 ACE 服务/驱动。（测试可替换）"""
    try:
        import sysprobe
        return sysprobe.ace_stop()
    except Exception as e:
        return {"attempted": [], "stopped": [], "failed": {},
                "still_running": [], "error": str(e)}


def _retry_ready(e: dict, now: float) -> bool:
    """任务是否到点可启动（v1.10.16：失败重跑先等 retry_delay_sec，等待期不计
    入可启动待跑，不会被调度提前拉起）。"""
    try:
        return float(e.get("retry_after") or 0) <= now
    except (TypeError, ValueError):
        return True


class QueueRunner:
    """跑一次执行列表（entries 来自 build_execution_plan）。同步执行，GUI 侧放 QThread。

    调度规则（v1.10.15）：
      - 并发上限 settings.concurrency（默认 2，钳 1..2）；同一时刻最多 1 个前台；
      - 后台优先：有待跑后台先起后台，延迟 bg_delay_sec 后再起前台配对；
      - 前台结束立刻接下一个前台（与仍在跑的后台配对）；后台结束时若前台还在跑，
        要等这个前台结束才起下一个后台（下一个后台起来后再按延迟配前台）；
      - 无前台待跑/在跑时：后台按「对应的游戏」（关联程序库条目名，否则任务名）
        判定并发——同一 MuMu 设备（同一游戏；game_key `mumu:<多开号>`，读不到按默认 0 号设备）一次只跑 1 个（等它结束）、不同设备可并发（v1.10.20）；
      - 单独运行独占：运行中不启动任何任务，排到队首且槽位清空才开始；
      - 退出码 0 = 成功；非 0 / 超时强杀 / 启动失败 = 失败；
      - 失败在本次会话内最多自动重跑 max_retries 次（默认 1），追加队尾；
        重跑前先等待 retry_delay_sec 秒（默认 30，v1.10.16：失败后等一段时间
        再二次启动，不立刻反复请求启动）；成功归零 fail_count；超上限标失败待处理；
      - 停止：运行中被强杀记失败（写 last_failure、fail_count+1、不重跑）；
        未执行的在本次列表记 failed，不写持久失败字段。
    """

    def __init__(self, entries, settings, cancel, emit=None, spawn=None, kill=None,
                 trigger="manual", run_id=None, tick_sec=0.2):
        self.entries: List[dict] = []
        for e in entries or []:
            it = dict(e)
            it["tags"] = list(it.get("tags") or [])
            it["deps"] = [str(d or "").strip()
                          for d in (it.get("deps") or []) if str(d or "").strip()]
            it["status"] = "pending"
            it["attempt"] = 0
            it["started_at"] = ""
            it["ended_at"] = ""
            it["elapsed_sec"] = 0
            it["detail"] = str(it.get("detail") or "")
            self.entries.append(it)
        # 环剪除（v1.10.45）：配置载入由 sanitize_queue 兜底，但运行中热加入
        # （add_entries）可能绕过清洗；能环回自身的条目 deps 清空，避免互相等待死锁
        graph = {e.get("item_id"): list(e.get("deps") or []) for e in self.entries}

        def _reaches(nid, target):
            stack = list(graph.get(nid) or ())
            seen = set()
            while stack:
                u = stack.pop()
                if u == target:
                    return True
                if u in seen:
                    continue
                seen.add(u)
                stack.extend(graph.get(u) or ())
            return False

        for e in self.entries:
            iid = e.get("item_id")
            if iid and _reaches(iid, iid):
                e["deps"] = []
        self.settings = dict(settings or {})
        self.cancel = cancel
        self._emit = emit
        self._spawn = spawn or _default_spawn
        self._kill = kill or kill_tree
        self.trigger = trigger
        self.run_id = run_id or (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4])
        self.tick_sec = max(0.01, float(tick_sec))
        self.concurrency = max(1, min(2, int(_to_number(self.settings.get("concurrency"), 2))))
        self.bg_delay = max(0.0, float(_to_number(self.settings.get("bg_delay_sec"), 3)))
        self.max_retries = max(0, int(_to_number(self.settings.get("max_retries"), 1)))
        self.retry_delay = max(0.0, float(_to_number(
            self.settings.get("retry_delay_sec"),
            DEFAULT_SETTINGS["retry_delay_sec"])))
        self.bg_ready_timeout = max(0.0, float(_to_number(
            self.settings.get("bg_ready_timeout_sec"),
            DEFAULT_SETTINGS["bg_ready_timeout_sec"])))
        fm = str(self.settings.get("finish_mode") or "script_closed").strip().lower()
        self.finish_mode = fm if fm in FINISH_MODES else "script_closed"
        self.pending: List[dict] = []
        self.running: Dict[str, dict] = {}
        self.gate_until = 0.0
        self._gate_armed = False
        self._gate_gp: list = []            # 门控等后台拉起的游戏进程名（v1.10.17）
        self._gate_deadline = 0.0
        self._gate_bg_name = ""
        self._gate_gp_ready = False
        # v1.10.28：模拟器后台按「对应的 MuMu 多开设备」判断就绪（同进程名多开互不干扰）
        self._gate_emu_target = None
        self._gate_emu_next = 0.0
        self._gate_emu_flags = (None, None)
        self._guard_ts = 0.0
        self._fg_log_ts = 0.0
        # v1.10.56：重复运行弹窗自动关闭（每 0.5s 探测、按 hwnd 记次数）
        self._popup_ts = 0.0
        self._popup_hwnds: dict = {}
        # v1.10.56：已设为 HWND_TOPMOST 的窗口（任务结束/停止时恢复）
        self._topmost_hwnds: dict = {}
        # v1.10.53：切前台守卫状态机（降噪 + 记录当前前台窗口）
        self._fg_state = None            # None | "ok" | "forced" | "fail"
        self._fg_fail_count = 0
        self._fg_fail_since = 0.0
        self._fg_fail_sig = ""
        self._fg_fail_log_ts = 0.0
        # v1.10.53：会话锁定检测 / ACE 残留 / 智能看护参数
        self._session_ts = 0.0
        self._session_locked = None
        self.stop_reason = "用户停止"     # 停止原因（强制暂停等由启动方改写）
        self.adaptive_timeout = bool(self.settings.get("adaptive_timeout", True))
        self.silence_sec = max(0.0, float(_to_number(
            self.settings.get("silence_timeout_min"),
            DEFAULT_SETTINGS["silence_timeout_min"])) * 60.0)
        rll = _to_number(self.settings.get("repeat_line_limit"),
                         DEFAULT_REPEAT_LINE_LIMIT)
        self.repeat_limit = max(0, int(rll)) if rll is not None else DEFAULT_REPEAT_LINE_LIMIT
        self.fail_detect = bool(self.settings.get("fail_detect", True))
        self.fail_grace = max(0.0, float(_to_number(
            self.settings.get("fail_detect_grace_sec"),
            DEFAULT_SETTINGS["fail_detect_grace_sec"])))
        self.failshot = bool(self.settings.get("failshot", True))
        self.ace_cleanup = bool(self.settings.get("ace_cleanup", True))
        # v1.10.24 运行中热加入：GUI 线程投递新任务批次，主循环下一拍并入 pending
        self._inbox: List[List[dict]] = []
        # v1.10.29 运行中取消待执行：GUI 线程投递 {item_id: 原因}，只影响 pending
        self._skip_inbox: List[Tuple[str, str]] = []
        self._inbox_lock = threading.Lock()
        self._finished = False
        self._paused = threading.Event()   # v1.10.46：暂停（不启动新任务，运行中的照常结束）
        self.state = default_state()
        self.last_run = None
        self.status = "running"

    # ---------- 运行中加入任务（v1.10.24） ----------
    def add_entries(self, entries) -> bool:
        """线程安全投递新任务（队列运行中编辑/刷新点到点自动加入）。

        只入 inbox，由主循环 `_drain_inbox()` 并入 entries/pending；已结束的
        轮次返回 False（由调用方等下轮）。
        v1.10.27：`_finished` 判定与入队放在同一把锁内，并与主循环收尾置
        `_finished` 的锁配对，避免「刚判定没结束、任务已结束」时被吞掉。"""
        batch = [dict(e) for e in (entries or []) if isinstance(e, dict)]
        if not batch:
            return False
        with self._inbox_lock:
            if self._finished or self.cancel.is_set():
                return False
            self._inbox.append(batch)
        return True

    def skip_pending(self, reasons: dict) -> bool:
        """线程安全投递「取消待执行任务」（v1.10.29）。

        运行中删除 / 停用任务或标签筛选变化时，把尚未启动的 pending 条目取消：
        reasons: {item_id: 原因}。只影响 pending（已运行的不动）；主循环下一拍
        由 _drain_inbox 处理：移出 pending，标 skipped，detail 以「未执行：」开头
        （不参与本轮已执行统计与自动重跑）。已结束的轮次返回 False。"""
        req = []
        for k, v in (reasons or {}).items():
            iid = str(k or "").strip()
            if iid:
                req.append((iid, str(v or "").strip()))
        if not req:
            return False
        with self._inbox_lock:
            if self._finished:
                return False
            self._skip_inbox.extend(req)
        return True

    def _drain_inbox(self) -> int:
        with self._inbox_lock:
            batches = self._inbox
            self._inbox = []
            skip_req = self._skip_inbox
            self._skip_inbox = []
        skipped_now: List[dict] = []
        if skip_req:
            skip_map: Dict[str, str] = {}
            for iid, reason in skip_req:
                if iid not in skip_map or (not skip_map[iid] and reason):
                    skip_map[iid] = reason
            now_txt = format_time(time.time())
            for e in list(self.pending):
                iid = str(e.get("item_id") or "")
                if e.get("status") != "pending" or iid not in skip_map:
                    continue
                self.pending.remove(e)
                e["status"] = "skipped"
                e["ended_at"] = now_txt
                e["detail"] = "未执行：" + (skip_map[iid] or "任务已不可执行")
                skipped_now.append(e)
        if not batches and not skipped_now:
            return 0
        known = {str(e.get("item_id") or "") for e in self.entries}
        added: List[dict] = []
        for batch in batches:
            for raw in batch:
                iid = str(raw.get("item_id") or "")
                if not iid or iid in known:
                    continue
                it = dict(raw)
                it["tags"] = list(it.get("tags") or [])
                it["status"] = "pending"
                it["attempt"] = 0
                it["started_at"] = ""
                it["ended_at"] = ""
                it["elapsed_sec"] = 0
                it["detail"] = str(it.get("detail") or "")
                known.add(iid)
                self.entries.append(it)
                self.pending.append(it)
                added.append(it)
        for it in skipped_now:
            log.write("取消待执行任务「%s」：%s"
                      % (it.get("name") or "", it.get("detail") or ""), "WARN")
            self._entry_ev(it)
        if not added:
            if skipped_now:
                if self.last_run is not None:
                    self.last_run["entries"] = [dict(e) for e in self.entries]
                    self._save()
            return 0
        for it in added:
            log.write("运行中加入任务「%s」（%s，待执行共 %d 项）"
                      % (it.get("name") or "",
                         {"fg": "前台", "bg": "后台", "solo": "单独运行"}.get(
                             it.get("kind"), it.get("kind") or ""),
                         len(self.pending)))
        if self.last_run is not None:
            self.last_run["entries"] = [dict(e) for e in self.entries]
            self._save()
        self._event(kind="plan", run_id=self.run_id,
                    entries=[dict(e) for e in self.entries],
                    added=[dict(e) for e in added])
        return len(added)

    # ---------- 事件 / 持久化 ----------
    def _event(self, **ev) -> None:
        try:
            self._emit(ev)
        except Exception:
            pass

    def _save(self) -> None:
        # 每次落盘都带上最新条目状态：运行中崩溃 / 强退后，执行窗口回看能拿到中途进度
        if self.last_run is not None:
            self.last_run["entries"] = [dict(e) for e in self.entries]
        self.state["last_run"] = self.last_run
        save_queue_state(self.state)

    def _entry_ev(self, entry: dict) -> None:
        self._event(kind="entry", run_id=self.run_id, entry=dict(entry))

    def _has_pending(self, kind: str, now: Optional[float] = None,
                     allow_low: bool = True) -> bool:
        """是否存在「到点可启动」的某类待跑任务（重跑等待中 / 依赖未满足的不计）。

        v1.10.56：allow_low=False 时忽略低优先级条目（高/中尚有可跑任务）。
        """
        now = time.time() if now is None else now
        return any(e.get("kind") == kind and _retry_ready(e, now)
                   and not self._dep_waiting_names(e)
                   and (allow_low or automation.norm_priority(
                       e.get("prog_priority")) != "low")
                   for e in self.pending)

    def _pop_pending(self, kind: str, now: Optional[float] = None,
                     allow_low: bool = True) -> Optional[dict]:
        """取出优先级最高、到点可启动的某类待跑任务（同档保持手动顺序）。"""
        now = time.time() if now is None else now
        cands = [(i, e) for i, e in enumerate(self.pending)
                 if e.get("kind") == kind and _retry_ready(e, now)
                 and not self._dep_waiting_names(e)
                 and (allow_low or automation.norm_priority(
                     e.get("prog_priority")) != "low")]
        if not cands:
            return None
        i, _e = min(cands, key=lambda p: (
            automation.PRIORITY_RANK.get(
                automation.norm_priority(p[1].get("prog_priority")), 1), p[0]))
        return self.pending.pop(i)

    # ---------- 任务依赖（v1.10.45） ----------
    def _dep_failed_names(self, entry: dict) -> List[str]:
        """entry 的依赖里已失败（failed/timeout）的任务名列表。"""
        deps = entry.get("deps") or []
        if not deps:
            return []
        by_id = {e.get("item_id"): e for e in self.entries}
        out: List[str] = []
        for d in deps:
            de = by_id.get(d)
            if de is None or de is entry:
                continue            # 依赖任务不在本轮列表 → 不约束
            if de.get("status") in ("failed", "timeout"):
                out.append(str(de.get("name") or d))
        return out

    def _dep_waiting_names(self, entry: dict) -> List[str]:
        """entry 的依赖里还没出结果（待跑/运行中/重跑等待）的任务名列表。

        依赖任务不在本轮列表、已成功或被跳过/取消 → 视为满足，不算等待。
        """
        deps = entry.get("deps") or []
        if not deps:
            return []
        by_id = {e.get("item_id"): e for e in self.entries}
        out: List[str] = []
        for d in deps:
            de = by_id.get(d)
            if de is None or de is entry:
                continue
            st = str(de.get("status") or "")
            if st in ("done", "skipped", "failed", "timeout"):
                continue            # 有结论的都不算等待（失败由 _dep_failed_names 处理）
            out.append(str(de.get("name") or d))
        return out

    def _fail_dep_blocked(self, now: float) -> None:
        """依赖任务已失败的待跑条目：标失败并移出队列（不执行、不重跑、
        不写持久失败记录——与「用户停止」的未执行条目同一待遇）。"""
        for e in list(self.pending):
            bad = self._dep_failed_names(e)
            if not bad:
                continue
            self.pending.remove(e)
            e["status"] = "failed"
            e["ended_at"] = format_time(now)
            e["detail"] = "未执行：依赖任务「%s」失败" % "、".join(bad)
            log.write("任务「%s」%s（不执行、不重跑）" % (e["name"], e["detail"]), "WARN")
            self._entry_ev(e)

    # ---------- 主流程 ----------
    def run(self) -> dict:
        started = time.time()
        log.cleanup()
        try:
            cleanup_failshots()
        except Exception:
            pass
        self.state = load_queue_state()
        self.pending = list(self.entries)
        self.running = {}
        self.gate_until = 0.0
        self._gate_armed = False
        self._gate_gp = []
        self._gate_deadline = 0.0
        self._gate_bg_name = ""
        self._gate_gp_ready = False
        self._gate_emu_target = None
        self._gate_emu_next = 0.0
        self._gate_emu_flags = (None, None)
        self._guard_ts = 0.0
        self._fg_log_ts = 0.0
        # v1.10.56：重复运行弹窗自动关闭（每 0.5s 探测、按 hwnd 记次数）
        self._popup_ts = 0.0
        self._popup_hwnds: dict = {}
        # v1.10.56：已设为 HWND_TOPMOST 的窗口（任务结束/停止时恢复）
        self._topmost_hwnds: dict = {}
        self._fg_state = None
        self._fg_fail_count = 0
        self._fg_fail_since = 0.0
        self._fg_fail_sig = ""
        self._fg_fail_log_ts = 0.0
        self._session_ts = 0.0
        self._session_locked = None
        self.status = "running"
        self.last_run = {
            "run_id": self.run_id, "trigger": self.trigger,
            "started_at": format_time(started), "ended_at": "",
            "status": "running",
            "entries": [dict(e) for e in self.entries],
        }
        n_fg = sum(1 for e in self.entries if e.get("kind") == SCHED_FG)
        n_bg = sum(1 for e in self.entries if e.get("kind") == SCHED_BG)
        if self.entries:
            log.write("===== 开始执行队列（%s）：共 %d 项（前台 %d，后台 %d），"
                      "并发上限 %d，重跑上限 %d ====="
                      % (self.run_id, len(self.entries), n_fg, n_bg,
                         self.concurrency, self.max_retries))
        else:
            log.write("===== 执行队列（%s）：没有可执行任务 =====" % self.run_id)
        self._save()
        self._event(kind="run_start", run_id=self.run_id, trigger=self.trigger,
                    total=len(self.entries),
                    entries=[dict(e) for e in self.entries])

        stopped = False
        err_streak = 0
        while True:
            if self.cancel.is_set():
                stopped = True
                break
            # v1.10.54：主循环单拍异常隔离——任何一拍里未预期的异常只记 ERROR 并
            # 继续下一拍（暂停/状态落盘等已各自容错）；连续失败达阈值才熔断中止，
            # 避免调度线程直接死掉、界面永远停在「运行中」。
            try:
                if self._paused.is_set():
                    # v1.10.46 暂停：不启动新任务；运行中的照常收割/判超时，
                    # 待跑列表原样保留，继续后从断点接着调度
                    now = time.time()
                    self._reap(now)
                    self.cancel.wait(self.tick_sec)
                    err_streak = 0
                    continue
                self._drain_inbox()
                now = time.time()
                self._track_games(now)
                self._reap(now)
                self._fill(now)
                self._guard_fg_windows(now)
                self._dismiss_blocking_popups(now)
                self._check_session(now)
                if not self.pending and not self.running:
                    # 恰好在这拍空档来的热加入任务不能漏：再收一次 inbox 才判定结束
                    self._drain_inbox()
                    if not self.pending and not self.running:
                        # v1.10.27：在锁内置结束标志并确认 inbox 为空，消除与
                        # add_entries() 的竞态（要么它被拒绝，要么下面继续收）
                        with self._inbox_lock:
                            if not self._inbox:
                                self._finished = True
                                break
                        self._drain_inbox()
                err_streak = 0
            except Exception as e:
                err_streak += 1
                # v1.10.55：记下最后一次主循环异常摘要，熔断时随通知/汇总带出
                self._last_loop_error = "%s: %s" % (type(e).__name__, e)
                try:
                    log.write("调度主循环异常（连续第 %d 次，已隔离继续）：%s\n%s"
                              % (err_streak, e, traceback.format_exc()), "ERROR")
                except Exception:
                    pass
                if err_streak >= MAIN_LOOP_ERROR_LIMIT:
                    try:
                        log.write("调度主循环连续 %d 次异常，判定无法恢复：中止本轮队列"
                                  % err_streak, "ERROR")
                    except Exception:
                        pass
                    if str(getattr(self, "stop_reason", "") or "用户停止") == "用户停止":
                        self.stop_reason = "调度异常中止"
                    # v1.10.55：中止原因随 last_run 带给界面/通知侧，无人值守可感知
                    self.last_run["abort_reason"] = (
                        "调度主循环连续 %d 次异常，最后错误：%s"
                        % (err_streak, str(getattr(self, "_last_loop_error", "") or e)))
                    stopped = True
                    break
            self.cancel.wait(self.tick_sec)

        with self._inbox_lock:
            self._finished = True
        if stopped:
            self._stop(time.time())
        else:
            self._finish(time.time())
        self._restore_topmost()
        return self.last_run

    def set_paused(self, on: bool) -> None:
        """v1.10.46：暂停 / 继续（只影响启动新任务；运行中的照常结束）。"""
        if on:
            self._paused.set()
        else:
            self._paused.clear()

    def is_paused(self) -> bool:
        return self._paused.is_set()

    def set_stop_reason(self, reason: str) -> None:
        """v1.10.53：由启动方在 cancel 前改写停止原因（如「定时强制暂停」）。

        只影响停止时写入的条目说明与日志文案（未执行/强杀），不改判定语义。"""
        r = str(reason or "").strip()
        if r:
            self.stop_reason = r

    def _reap(self, now: float) -> None:
        """收割运行中的任务（v1.10.54：单个任务的意外异常不再拖垮整轮收割）。"""
        for _iid, slot in list(self.running.items()):
            try:
                self._reap_one(slot, now)
            except Exception as e:
                self._recover_reap_failure(slot, now, e)

    def _recover_reap_failure(self, slot: dict, now: float, exc: Exception) -> None:
        """收割某任务时出现未预期异常：尽量收尾为失败并写 ERROR，保证主循环继续。"""
        entry = slot.get("entry") or {}
        name = str(entry.get("name") or "?")
        try:
            log.write("任务「%s」结束处理异常，按失败收尾：%s\n%s"
                      % (name, exc, traceback.format_exc()), "ERROR")
        except Exception:
            pass
        iid = entry.get("item_id")
        try:
            if iid is not None:
                self.running.pop(iid, None)
        except Exception:
            pass
        proc = slot.get("proc")
        try:
            if proc is not None and proc.poll() is None:
                self._kill(getattr(proc, "pid", 0))
        except Exception:
            pass
        tail = ""
        try:
            tail = read_output_tail(proc)
        except Exception:
            tail = ""
        try:
            cleanup_output_tail(proc)
        except Exception:
            pass
        detail = "结束处理异常：%s" % exc
        try:
            entry["ended_at"] = format_time(now)
            entry["elapsed_sec"] = max(0, int(now - float(slot.get("started_at") or now)))
            entry["status"] = "failed"
            entry["detail"] = detail
        except Exception:
            pass
        try:
            self._close_task_script(slot)
        except Exception:
            pass
        try:
            self._close_task_game(entry)
        except Exception:
            pass
        try:
            self._on_failure(entry, format_time(now), "failed", detail, tail=tail)
        except Exception:
            # 连失败落账都异常：至少保证条目与状态文件不悬空
            try:
                self._entry_ev(entry)
                self._save()
            except Exception:
                pass

    def _reap_one(self, slot: dict, now: float) -> None:
        entry = slot["entry"]
        # v1.10.50：龙息神迹任务先看 WeGame 登录窗口（持续 20 秒才结束任务）
        if _is_dragonheir_entry(entry) and self._wegame_login_check(slot, now):
            return
        proc = slot["proc"]
        try:
            rc = proc.poll()
        except Exception:
            rc = -1
        if rc is not None and slot.get("proc_rc") is None:
            slot["proc_rc"] = rc
        elapsed = now - slot["started_at"]
        # v1.10.53：失败输出早判 / 输出静默看门狗（进程还活着时提前止损，不等超时）
        if rc is None:
            early = self._probe_output(slot, now)
            if early:
                try:
                    self._kill(getattr(proc, "pid", 0))
                except Exception:
                    pass
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
                try:
                    rc = proc.poll()
                except Exception:
                    rc = None
                if slot.get("proc_rc") is None:
                    slot["proc_rc"] = rc
                self._complete(slot, now, rc=rc, ok=False, detail=early[1])
                return
        if elapsed >= slot["timeout_sec"]:
            if rc is None:
                try:
                    self._kill(getattr(proc, "pid", 0))
                except Exception:
                    pass
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
                try:
                    rc = proc.poll()
                except Exception:
                    rc = None
            self._complete(slot, now, rc=rc, timeout=True)
            return
        act, detail = self._judge_finish(slot, rc, elapsed, now)
        # v1.10.53：输出里出现过强失败标记（如「任务流程失败」「停止前状态：FAILED」）
        # 时，即使进程 0 码退出 / 游戏进程退出被旧口径判完成，也按失败记
        if (act == "done" and self.fail_detect and slot.get("fail_hit_strong")
                and slot.get("fail_hit")):
            act = "fail"
            detail = "检测到失败输出「%s」，判定失败" % slot.get("fail_hit")
        if act in ("done", "fail"):
            self._complete(slot, now, rc=rc, ok=(act == "done"), detail=detail)

    def _probe_auto_logs(self, slot: dict, now: float):
        """v1.10.56：读任务自身自动化日志增量（debug/logs/log 下 *.log）。

        启动时记录各文件 size 作基线，只看此后新增字节；连续重复行达阈值即判失败。
        """
        if now - float(slot.get("auto_scan_ts") or 0.0) < AUTO_LOG_SCAN_INTERVAL:
            return None
        slot["auto_scan_ts"] = now
        state: dict = slot.setdefault("auto_files", {})
        files = _task_auto_logs(slot.get("entry") or {})
        for fp in list(state):
            if fp not in files:
                state.pop(fp, None)
        for fp in files:
            try:
                size = os.path.getsize(fp)
            except OSError:
                continue
            prev = state.get(fp)
            if prev is None:
                state[fp] = size
                continue
            if size < prev:
                state[fp] = size      # 日志轮转 / 清空
                continue
            if size > prev:
                state[fp] = size
                txt = _read_range_text(fp, prev, size)
                if txt:
                    slot["last_auto_ts"] = now
                    slot["auto_log_seen"] = True
                    det = slot.get("rep_auto")
                    hit = det.feed(txt, now) if det is not None else None
                    if hit:
                        dur = max(0.0, now - float(det.since or now))
                        return ("repeat_line",
                                "自动化日志连续 %d 行重复（%s），持续 %.1f 分钟，"
                                "判定卡死（提前结束，不等超时）"
                                % (hit[1], hit[0][:80], dur / 60.0))
        return None

    def _probe_output(self, slot: dict, now: float):
        """v1.10.56：输出流 + 任务自身自动化日志双通道监控：

        1) 失败输出早判：命中强/软失败标记后等 fail_detect_grace_sec 秒，进程仍不退
           就返回提前结束原因；强信号还会覆盖进程自然退出的「完成」判定（见 _reap）。
        2) 连续重复行判失败：任一通道归一化后连续 repeat_line_limit 行相同且持续
           DEFAULT_REPEAT_MIN_SEC 秒（高频轮询行需 POLL_REPEAT_LINE_LIMIT 行），
           判定自动化陷入重试循环并终止该任务；短时高速刷屏不误杀。
        3) 双通道静默看门狗：任一通道产出过内容后启用，两个通道同时静默
           silence_sec（默认 3 分钟）才判定卡死（纯 GUI 无输出程序不误杀）。
        返回 (kind, detail) 或 None。
        """
        name = str((slot.get("entry") or {}).get("name") or "")
        path = str(slot.get("tail_path") or "")
        if path:
            try:
                size = os.path.getsize(path) if os.path.exists(path) else 0
            except OSError:
                size = int(slot.get("tail_size") or 0)
            prev = int(slot.get("tail_size") or 0)
            if size > prev:
                slot["tail_size"] = size
                slot["last_out_ts"] = now
                slot["out_seen"] = True
                det = slot.get("rep_out")
                hit = det.feed(_read_range_text(path, prev, size), now) if det else None
                if hit:
                    dur = max(0.0, now - float(det.since or now))
                    return ("repeat_line",
                            "任务输出连续 %d 行重复（%s），持续 %.1f 分钟，"
                            "判定卡死（提前结束，不等超时）"
                            % (hit[1], hit[0][:80], dur / 60.0))
            if self.fail_detect and not slot.get("fail_hit_strong"):
                if (not slot.get("scan_done")) or size != slot.get("scan_size"):
                    slot["scan_size"] = size
                    slot["scan_done"] = True
                    hit = scan_fail_output(_read_tail_text(path))
                    if hit:
                        kw, strong = hit
                        if strong or not slot.get("fail_hit"):
                            slot["fail_hit"] = kw
                            if strong:
                                slot["fail_hit_strong"] = True
                            if slot.get("fail_hit_ts") in (None, 0, 0.0):
                                slot["fail_hit_ts"] = now
                            log.write(
                                "任务「%s」输出中出现失败标记「%s」→ 等待进程自行退出"
                                "（最多 %g 秒），逾期未退将提前结束"
                                % (name, kw, self.fail_grace),
                                "WARN")
            if slot.get("fail_hit"):
                hit_ts = float(slot.get("fail_hit_ts") or now)
                if now - hit_ts >= self.fail_grace:
                    return ("fail_output",
                            "检测到失败输出「%s」，进程未退出已提前结束（不等超时）"
                            % slot.get("fail_hit"))
        # 任务自身自动化日志通道
        early = self._probe_auto_logs(slot, now)
        if early:
            return early
        if self.silence_sec > 0 and (slot.get("out_seen") or slot.get("auto_log_seen")):
            last_ts = max(float(slot.get("last_out_ts") or slot.get("started_at") or now),
                          float(slot.get("last_auto_ts") or slot.get("started_at") or now))
            gap = max(0.0, now - last_ts)
            if (not slot.get("silence_warned")
                    and gap >= self.silence_sec * SILENCE_WARN_RATIO):
                slot["silence_warned"] = True
                log.write("任务「%s」已 %.1f 分钟无任何日志变化，疑似卡住"
                          "（%g 分钟双通道无变化将判定卡死）"
                          % (name, gap / 60.0, self.silence_sec / 60.0), "WARN")
            if gap >= self.silence_sec:
                return ("silence",
                        "日志静默 %g 分钟（输出流+自动化日志均无变化），判定卡死"
                        "（提前结束，不等超时）" % (self.silence_sec / 60.0))
        return None

    def _check_session(self, now: float) -> None:
        """v1.10.53：队列运行期间每 10 秒探测一次桌面会话锁定/断开，状态变化时写日志。"""
        if now - self._session_ts < SESSION_CHECK_INTERVAL:
            return
        self._session_ts = now
        if not self.running and not self.pending:
            self._session_locked = None
            return
        try:
            locked, detail = _session_probe()
        except Exception:
            return
        locked = bool(locked)
        if self._session_locked is None:
            self._session_locked = locked
            if locked:
                self._on_session_change(True, detail)
            return
        if locked != bool(self._session_locked):
            self._session_locked = locked
            self._on_session_change(locked, detail)

    def _on_session_change(self, locked: bool, detail: str) -> None:
        if locked:
            msg = ("检测到桌面会话已锁定/断开（%s）：前台任务可能拿不到焦点，"
                   "若随后切前台失败请优先检查会话状态" % (detail or "未知"))
            log.write(msg, "WARN")
            self._event(kind="session_warn", locked=True, line=msg)
        else:
            msg = "桌面会话已恢复（解锁/重连），队列继续运行"
            log.write(msg)
            self._event(kind="session_warn", locked=False, line=msg)

    def _wegame_login_check(self, slot: dict, now: float) -> bool:
        """运行中的龙息神迹任务是否触发 WeGame 重新登录终止。

        返回 True 表示本轮已把任务提前结束；False 表示继续走正常结束判定。
        """
        try:
            import automation as _auto
            visible = bool(_auto.wegame_login_window_visible())
        except Exception:
            visible = False
        if not visible:
            slot["wg_since"] = None
            return False
        since = slot.get("wg_since")
        if since is None:
            slot["wg_since"] = float(now)
            log.write("任务「%s」检测到 WeGame 登录窗口，持续 %g 秒后结束任务"
                      % (str(slot["entry"].get("name") or "未命名任务"),
                         WEGAME_LOGIN_CONFIRM_SEC), "WARN")
            return False
        if float(now) - float(since) < WEGAME_LOGIN_CONFIRM_SEC:
            return False
        self._abort_wegame(slot, float(now))
        return True

    def _abort_wegame(self, slot: dict, now: float) -> None:
        """WeGame 需要重新登录：强杀脚本/游戏并把任务记失败、不自动重跑。"""
        entry = slot["entry"]
        proc = slot.get("proc")
        try:
            self._kill(getattr(proc, "pid", 0))
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
        except Exception:
            pass
        try:
            rc = proc.poll()
        except Exception:
            rc = None
        entry["no_retry"] = True
        detail = "WeGame 需要重新登录，已结束任务（不自动重跑）"
        log.write("任务「%s」%s" % (entry.get("name") or "未命名任务", detail), "WARN")
        self._event(kind="log", line="任务「%s」%s" % (
            entry.get("name") or "未命名任务", detail))
        # v1.10.51：额外发一条事件，供界面按设置决定是否推送「需要重新登录」提醒
        try:
            self._event(kind="wegame_login", name=str(entry.get("name") or "未命名任务"),
                        detail=detail, item_id=str(entry.get("item_id") or ""))
        except Exception:
            pass
        self._complete(slot, now, rc=rc, ok=False, detail=detail)

    def _try_start(self, entry: dict, now: float) -> None:
        """启动单个任务（v1.10.54 异常隔离：启动阶段未预期异常记为失败，不拖垮调度）。"""
        name = str(entry.get("name") or "?")
        try:
            self._start(entry, now)
        except Exception as e:
            try:
                log.write("任务「%s」启动阶段异常：%s\n%s"
                          % (name, e, traceback.format_exc()), "ERROR")
            except Exception:
                pass
            try:
                entry["ended_at"] = format_time(now)
                entry["status"] = "failed"
                entry["detail"] = "启动异常：%s" % e
                self._entry_ev(entry)
                self._save()
            except Exception:
                pass

    def _fill(self, now: float) -> None:
        """调度决策（v1.10.15 规则）。

        1. 单独运行独占：运行中不启动任何任务；排到队首（前面任务都已处理）时
           等其他全部结束才开始。
        2. 后台优先：有待跑后台且没有后台在跑时先起后台（当前有前台在跑则
           不启动——后台结束要等前台任务结束后才起下一个后台），并给前台
           武装门控：至少等 bg_delay 秒，且等后台任务的「游戏进程」拉起
           （v1.10.17：后台程序与游戏进程全部拉起后才起前台；超过
           bg_ready_timeout_sec 仍未检测到则放行并在日志说明）。
        3. 前台：门控放行后起前台（无后台待跑时立刻起）；前台结束时若有待跑
           前台立刻接上（与仍在跑的后台配对）。
        4. 无前台待跑/在跑：后台按「对应游戏/模拟器设备」判定并发——同设备
           （同游戏）一次只跑 1 个，不同设备可并发（受 concurrency 上限约束）。
        """
        while len(self.running) < self.concurrency and self.pending:
            # v1.10.45：依赖任务已失败的待跑条目先标失败移出（不执行、不重跑）
            self._fail_dep_blocked(now)
            if not self.pending:
                break   # 依赖级联可能清空待跑列表，避免越界
            if any(s["entry"].get("kind") == SCHED_SOLO
                   for s in self.running.values()):
                break
            # v1.10.56：低优先级门控——只要存在任何高/中优先级、到点可启动且
            # 依赖已满足的待跑任务，就禁止启动低优先级条目（含前台/后台/并发槽）
            allow_low = not any(
                automation.norm_priority(e.get("prog_priority")) != "low"
                and _retry_ready(e, now)
                and not self._dep_waiting_names(e)
                for e in self.pending)
            if self.pending[0].get("kind") == SCHED_SOLO:
                if self.running or not _retry_ready(self.pending[0], now):
                    break   # 独占轮到队首：等槽位全部清空 / 重跑等待到点
                if self._dep_waiting_names(self.pending[0]):
                    # v1.10.45：队首独占条目在等依赖，而依赖任务可能排在它后面
                    # （优先级排序会把独占沉到队首）——先放行后面第一个可启动的
                    # 任务，依赖链走完后独占自然轮到队首，不会死锁
                    alt_cands = [(i, e) for i, e in enumerate(self.pending[1:], 1)
                                 if _retry_ready(e, now)
                                 and not self._dep_waiting_names(e)
                                 and (allow_low or automation.norm_priority(
                                     e.get("prog_priority")) != "low")]
                    alt = (min(alt_cands, key=lambda p: (
                        automation.PRIORITY_RANK.get(
                            automation.norm_priority(p[1].get("prog_priority")), 1),
                        p[0]))[1] if alt_cands else None)
                    if alt is None:
                        break
                    self.pending.remove(alt)
                    self._try_start(alt, now)
                    continue
                entry = self.pending.pop(0)
                self._try_start(entry, now)
                continue
            fg_running = any(s["entry"].get("kind") == SCHED_FG
                             for s in self.running.values())
            bg_running = any(s["entry"].get("kind") == SCHED_BG
                             for s in self.running.values())
            has_fg = self._has_pending(SCHED_FG, now, allow_low=allow_low)
            has_bg = self._has_pending(SCHED_BG, now, allow_low=allow_low)
            if not has_fg:
                self._gate_armed = False
                self._gate_gp = []
            # 1) 后台优先：没有后台在跑时先起后台；有前台在跑则等前台结束
            #    （v1.10.15：后台结束后等前台结束才起下一个后台）
            if has_bg and not bg_running:
                if fg_running:
                    break
                entry = self._pop_pending(SCHED_BG, now, allow_low=allow_low)
                self._try_start(entry, now)
                if has_fg:
                    if not self._gate_armed:
                        self.gate_until = now + self.bg_delay
                        self._gate_armed = True
                    self._arm_gate_ready(entry, now)
                continue
            # 2) 前台：门控放行（最小延迟 + 后台游戏进程拉起）才起
            if has_fg and not fg_running:
                if not self._fg_gate_open(now, bg_running):
                    break
                entry = self._pop_pending(SCHED_FG, now, allow_low=allow_low)
                self._try_start(entry, now)
                self._gate_armed = False
                self._gate_gp = []
                continue
            # 3) 前台已全部处理完：后台按设备/游戏判定并发（同设备串行，不同设备并发）
            if has_bg and not has_fg and not fg_running:
                if self._emu_startup_busy(now):
                    break      # 已有模拟器后台在冷启动：等它设备就绪再起下一个（v1.10.31）
                running_games = {entry_game_key(s["entry"])
                                 for s in self.running.values()
                                 if s["entry"].get("kind") == SCHED_BG}
                bg_cands = [(i, e) for i, e in enumerate(self.pending)
                            if e.get("kind") == SCHED_BG
                            and _retry_ready(e, now)
                            and not self._dep_waiting_names(e)
                            and (allow_low or automation.norm_priority(
                                e.get("prog_priority")) != "low")
                            and entry_game_key(e) not in running_games]
                hit = (min(bg_cands, key=lambda p: (
                    automation.PRIORITY_RANK.get(
                        automation.norm_priority(p[1].get("prog_priority")), 1),
                    p[0]))[1] if bg_cands else None)
                if hit is None:
                    break          # 剩的都是同设备（同游戏）后台：等它结束
                self.pending.remove(hit)
                self._try_start(hit, now)
                continue
            break

    def _emu_startup_busy(self, now: float) -> bool:
        """是否已有模拟器后台任务正在冷启动（设备 adb 端口尚未打开，v1.10.31）。

        多个 MuMu 多开同时冷启动时，MFAAvalonia 各自调用 MuMuManager 容易并发冲突
        （实测双开冷启动时 MuMuManager version 卡死 → 设备起不来）；改为同一时刻
        只让一个模拟器后台进入冷启动，等它的设备端口打开后再起下一个。超过
        EMU_START_WAIT_MAX 秒仍未就绪则不再阻塞其它后台（避免死等）。"""
        for s in self.running.values():
            e = s.get("entry") or {}
            if e.get("kind") != SCHED_BG or not s.get("emu_target"):
                continue
            if now - float(s.get("started_at") or 0) >= EMU_START_WAIT_MAX:
                continue
            if self._slot_game_running(s, now):
                continue
            return True
        return False

    def _arm_gate_ready(self, bg_entry: dict, now: float) -> None:
        """记录前台门控要等的后台游戏进程（v1.10.17）。

        v1.10.28：模拟器游戏进程名（MuMuNxDevice.exe 等）是多开共用的，光看
        进程名会被「另一台设备已经开着」提前放行；能读到 M9A 配置里的目标
        多开号时改为按该设备自己的状态判定就绪。"""
        self._gate_gp = parse_proc_names(bg_entry.get("game_process"))
        self._gate_deadline = now + self.bg_ready_timeout
        self._gate_bg_name = str(bg_entry.get("name") or "")
        self._gate_gp_ready = False
        self._gate_emu_target = _emu_target_of_entry(bg_entry)
        self._gate_emu_next = 0.0
        self._gate_emu_flags = (None, None)

    def _fg_gate_open(self, now: float, bg_running: bool) -> bool:
        """前台门控放行判定：最小延迟到点，且后台任务的游戏进程已拉起。

        - 后台任务没填「游戏进程名」→ 只看最小延迟（老行为）；
        - 后台已退出 → 不再等它的游戏进程；
        - 模拟器后台且读得到目标多开号（v1.10.28）：按该 MuMu 设备的
          is_android_started 判定，不再被其它多开共用的模拟器进程名误放行；
          设备状态查询失败时仍回退到进程名判定；
        - 等满 bg_ready_timeout_sec 仍没检测到 → 放行并写日志（不死等）。
        """
        if now < self.gate_until:
            return False
        if not self._gate_gp or self._gate_gp_ready or not bg_running:
            return True
        ready = None
        if self._gate_emu_target:
            if now >= self._gate_emu_next:
                self._gate_emu_next = now + _MUMU_STATE_TTL
                self._gate_emu_flags = _emu_device_flags(self._gate_emu_target)
            ready = self._gate_emu_flags[1] if self._gate_emu_flags else None
        if ready is None:
            ready = _any_process_running(self._gate_gp)
            if ready:
                self._gate_gp_ready = True
                log.write("后台「%s」已全部拉起（游戏进程运行中：%s）→ 启动前台配对"
                          % (self._gate_bg_name, ", ".join(self._gate_gp)))
                return True
        elif ready:
            self._gate_gp_ready = True
            log.write("后台「%s」已全部拉起（MuMu 多开设备 %d 已启动）→ 启动前台配对"
                      % (self._gate_bg_name, self._gate_emu_target[1]))
            return True
        if now >= self._gate_deadline:
            self._gate_gp_ready = True
            exp = (", ".join(self._gate_gp)
                   + ("（MuMu 多开设备 %d）" % self._gate_emu_target[1]
                      if self._gate_emu_target else ""))
            log.write("等待后台「%s」游戏进程超时（%g 秒，期望：%s）→ 继续启动前台配对"
                      % (self._gate_bg_name, self.bg_ready_timeout, exp), "WARN")
            return True
        return False

    def _guard_fg_windows(self, now: float) -> None:
        """前台窗口守卫（v1.10.18 起；v1.10.53 增加结果校验与降噪）。

        运行中的前台任务填了「游戏进程」时约每 0.5 秒检查一次，若这些游戏进程的
        窗口不是当前前台窗口就强制置前（不对任何任务做最小化）。v1.10.53 起：
          - 复查 GetForegroundWindow 是否真的切过去（SetForegroundWindow 失败是
            静默的），失败时把当前前台窗口 exe + 标题写进 WARN 日志；
          - 同状态不再每 10 秒刷一行：首次立即记，之后每 5 分钟或前台窗口/状态
            变化时才记一次（一次故障不再刷出上千行）；恢复时记一条恢复日志。
        """
        if os.name != "nt":
            return
        fg_entries = [s["entry"] for s in self.running.values()
                      if s["entry"].get("kind") == SCHED_FG]
        if not fg_entries:
            self._restore_topmost()
            if self._fg_state not in (None, "ok"):
                self._fg_state = None
                self._fg_fail_count = 0
            return
        names = []
        for e in fg_entries:
            names.extend(parse_proc_names(e.get("game_process")))
        if not names:
            return
        if now - self._guard_ts < 0.5:
            return
        self._guard_ts = now
        try:
            res = force_foreground_windows(names)
        except Exception:
            return
        detail = getattr(res, "detail", None)
        tname = str(fg_entries[0].get("name") or "")
        gm_txt = ", ".join(parse_proc_names(fg_entries[0].get("game_process")))
        if not isinstance(detail, dict):
            # 兼容旧版/桩实现（只返回 hwnd 列表）：保留旧节流日志
            if res and now - self._fg_log_ts >= 10.0:
                self._fg_log_ts = now
                log.write("前台任务「%s」的游戏窗口不在前台 → 已强制切到前台（%s）"
                          % (tname, gm_txt))
            return
        if not detail.get("attempted"):
            if detail.get("already"):
                if self._fg_state == "fail":
                    log.write("前台任务「%s」已恢复前台（此前切前台失败 %d 次，持续约 %d 秒）"
                              % (tname, self._fg_fail_count,
                                 max(0, int(now - self._fg_fail_since))))
                self._fg_state = "ok"
                self._fg_fail_count = 0
                self._fg_fail_since = 0.0
            tm_h = detail.get("topmost_hwnd")
            if tm_h:
                self._restore_topmost(keep=(int(tm_h),))
                self._topmost_hwnds[int(tm_h)] = now
            # 其它未动作（如目标窗口尚未出现）不记失败，也不改变状态
            return
        if detail.get("ok"):
            if self._fg_state == "fail":
                log.write("前台任务「%s」已恢复前台（此前切前台失败 %d 次，持续约 %d 秒）"
                          % (tname, self._fg_fail_count,
                             max(0, int(now - self._fg_fail_since))))
            elif self._fg_state != "forced":
                fp = detail.get("fg_before") or {}
                log.write("前台任务「%s」的游戏窗口不在前台 → 已强制切到前台（%s；"
                          "切换前前台：%s「%s」）"
                          % (tname, gm_txt, fp.get("exe") or "?",
                             fp.get("title") or ""))
            tm_h = detail.get("topmost_hwnd") or (int(res[0]) if res else 0)
            if tm_h:
                self._restore_topmost(keep=(int(tm_h),))
                self._topmost_hwnds[int(tm_h)] = now
            self._fg_state = "forced"
            self._fg_fail_count = 0
            self._fg_fail_since = 0.0
            return
        # ---- 失败态：记录当前前台窗口 + 节流 ----
        fp = detail.get("fg_after") or detail.get("fg_before") or {}
        sig = "%s|%s" % (fp.get("exe") or "", fp.get("title") or "")
        if self._fg_state != "fail":
            self._fg_state = "fail"
            self._fg_fail_since = now
            self._fg_fail_count = 0
            self._fg_fail_sig = ""
            self._fg_fail_log_ts = 0.0
        self._fg_fail_count += 1
        first = self._fg_fail_log_ts <= 0.0
        changed = bool(self._fg_fail_sig) and sig != self._fg_fail_sig
        if first or changed or now - self._fg_fail_log_ts >= FG_FAIL_LOG_INTERVAL:
            self._fg_fail_log_ts = now
            self._fg_fail_sig = sig
            extra = ("" if first else
                     "（同一状态每 %g 分钟最多记一次）" % (FG_FAIL_LOG_INTERVAL / 60.0))
            log.write("前台任务「%s」切前台失败（%s）：当前前台：%s「%s」；"
                      "已连续失败 %d 次%s"
                      % (tname, detail.get("reason") or "未知原因",
                         fp.get("exe") or "?", fp.get("title") or "",
                         self._fg_fail_count, extra), "WARN")

    def _dismiss_blocking_popups(self, now: float) -> None:
        """v1.10.56：自动关闭「请勿执行两次 / 重复运行」类模态弹窗（0.5s 节流）。

        只处理属于当前运行任务进程树、或同名程序残留实例的窗口，避免误关
        系统/无关程序提示。首次 WM_CLOSE，仍存在则隔 1s 补发 WM_COMMAND(IDOK)。
        """
        if now - self._popup_ts < 0.5:
            return
        self._popup_ts = now
        if not self.running:
            if self._popup_hwnds:
                self._popup_hwnds.clear()
            return
        root_pids = []
        exe_names = set()
        for slot in self.running.values():
            proc = slot.get("proc")
            if proc is not None and getattr(proc, "pid", 0):
                root_pids.append(int(proc.pid))
            for p in parse_proc_names(slot["entry"].get("path")):
                exe_names.add(_proc_norm(os.path.basename(p)))
        try:
            pid_set = _pids_with_descendants(root_pids)
        except Exception:
            pid_set = set(root_pids)
        if exe_names:
            try:
                for _pid, _ppid, exe in _process_snapshot():
                    if exe in exe_names:
                        pid_set.add(int(_pid))
            except Exception:
                pass
        # 已关过的窗口若已消失，清理记录
        alive = {int(h) for h, _p in _top_windows()}
        for h in list(self._popup_hwnds):
            if h not in alive:
                self._popup_hwnds.pop(h, None)
        hwnd, desc = _find_popup_window(pid_set)
        if not hwnd:
            return
        rec = self._popup_hwnds.get(hwnd)
        if rec is None:
            self._popup_hwnds[hwnd] = {"ts": now, "n": 1}
            _post_popup_close(hwnd)
            log.write("检测到重复运行弹窗 → 已自动关闭：%s" % desc, "WARN")
        elif now - rec["ts"] >= 1.0 and rec["n"] < 3:
            rec["ts"] = now
            rec["n"] += 1
            _post_popup_close(hwnd, again=True)
            log.write("重复运行弹窗仍未关闭 → 补发确认消息（第 %d 次）：%s"
                      % (rec["n"], desc), "WARN")

    def _restore_topmost(self, keep=()) -> None:
        """v1.10.56：把不再属于当前前台任务的 TOPMOST 窗口恢复为普通层级。"""
        keep_set = {int(h) for h in (keep or ()) if h}
        stale = [h for h in list(self._topmost_hwnds) if h not in keep_set]
        if not stale:
            return
        try:
            clear_foreground_topmost(hwnds=stale)
        except Exception:
            pass
        for h in stale:
            self._topmost_hwnds.pop(h, None)

    def _start(self, entry: dict, now: float) -> None:
        entry["attempt"] = int(entry.get("attempt", 0)) + 1
        entry["status"] = "running"
        entry["started_at"] = format_time(now)
        entry["ended_at"] = ""
        entry["elapsed_sec"] = 0
        entry["retry_after"] = 0
        entry["detail"] = "运行中（第 %d 次尝试）" % entry["attempt"]
        kind_txt = {"bg": "后台", "solo": "单独运行"}.get(
            entry.get("kind"), "前台")
        # v1.10.53：超时时间（手动优先，其次按历史耗时自适应）+ 启动前预检
        timeout_min = self._effective_timeout_min(entry)
        if self.adaptive_timeout and not entry.get("timeout_custom"):
            base_tmo = float(entry.get("timeout_min") or 0) or float(
                self.settings.get("default_timeout_min")
                or DEFAULT_SETTINGS["default_timeout_min"])
            if timeout_min < base_tmo:
                log.write("任务「%s」按历史成功耗时自适应超时：%g 分钟（默认 %g 分钟）"
                          % (entry["name"], timeout_min, base_tmo))
        try:
            self._preflight_task(entry, now)
        except Exception:
            pass
        # v1.10.56：启动前按完整路径拦截残留实例（同名不同目录的 MFAAvalonia 互不干扰），
        # 避免自动化程序自己弹「请勿执行两次」模态框长期霸占屏幕与焦点。
        exe_path = os.path.expandvars(os.path.expanduser(
            str(entry.get("path") or "").strip()))
        if exe_path.lower().endswith(".exe"):
            try:
                want = os.path.normcase(os.path.normpath(os.path.abspath(exe_path)))
                dup = [p for p in (_running_exe_paths([os.path.basename(exe_path)]
                                                      ).get(want) or [])
                       if int(p) != int(os.getpid())]
                if dup:
                    msg = ("程序已在运行（PID %s），跳过启动以避免「请勿执行两次」弹窗"
                           % ", ".join(str(x) for x in dup[:5]))
                    log.write("任务「%s」%s" % (entry["name"], msg), "WARN")
                    entry["ended_at"] = format_time(now)
                    self._on_failure(entry, format_time(now), "failed", msg)
                    return
            except Exception:
                pass
        try:
            proc = self._spawn(entry)
        except Exception as e:
            log.write("任务「%s」启动失败：%s" % (entry["name"], e), "ERROR")
            entry["ended_at"] = format_time(now)
            self._on_failure(entry, format_time(now), "failed", "启动失败：%s" % e)
            return
        pid = getattr(proc, "pid", 0)
        auto_sizes: dict = {}
        if os.name == "nt":
            for fp in _task_auto_logs(entry):
                try:
                    auto_sizes[fp] = os.path.getsize(fp)
                except OSError:
                    pass
        self.running[entry["item_id"]] = {
            "entry": entry, "proc": proc, "started_at": now,
            "timeout_sec": max(0.05, timeout_min * 60.0), "timeout_min": timeout_min,
            "game_names": parse_proc_names(entry.get("game_process")),
            "game_seen": False,
            "script_seen": False,
            "proc_rc": None,
            # v1.10.28：模拟器任务按对应 MuMu 多开设备判游戏是否在跑
            "emu_target": _emu_target_of_entry(entry),
            "emu_next": 0.0,
            "emu_running": None,
            # v1.10.53：输出临时文件监控（失败输出早判 / 静默看门狗）
            "tail_path": str(getattr(proc, "_dc_tail_path", "") or ""),
            "tail_size": 0,
            "last_out_ts": now,
            "out_seen": False,
            "scan_done": False,
            "scan_size": -1,
            "fail_hit": "",
            "fail_hit_strong": False,
            "fail_hit_ts": 0.0,
            "silence_warned": False,
            # v1.10.56：双通道静默 + 连续重复行检测
            "auto_files": auto_sizes,
            "auto_scan_ts": 0.0,
            "last_auto_ts": now,
            "auto_log_seen": False,
            "rep_out": _RepeatLineDetector(self.repeat_limit),
            "rep_auto": _RepeatLineDetector(self.repeat_limit),
        }
        log.write("启动任务「%s」（%s，第 %d 次尝试）PID=%s"
                  % (entry["name"], kind_txt, entry["attempt"], pid))
        self._entry_ev(entry)
        self._save()

    def _effective_timeout_min(self, entry: dict) -> float:
        """v1.10.53：任务超时（分钟）——手动设置优先，其次按历史成功耗时自适应。

        - 单任务手动设置（timeout_custom）永远按手动值；
        - 否则在 adaptive_timeout 开启且该任务有 ≥3 次成功耗时记录时，取
          2×P90 估算（下限 20 分钟，且不超过基础超时；基础超时本身更小时不抬高）；
        - 其余退回基础超时（entry.timeout_min / 全局默认）。
        """
        base = float(entry.get("timeout_min") or 0) or float(
            self.settings.get("default_timeout_min")
            or DEFAULT_SETTINGS["default_timeout_min"])
        if entry.get("timeout_custom") or not self.adaptive_timeout:
            return base
        iid = str(entry.get("item_id") or "")
        if not iid:
            return base
        try:
            durs = [int(x) for x in (item_state(self.state, iid).get("durations") or [])
                    if isinstance(x, (int, float))]
        except Exception:
            durs = []
        if len(durs) < ADAPTIVE_MIN_SAMPLES:
            return base
        recent = sorted(durs[-DURATION_HISTORY_MAX:])
        rank = min(len(recent) - 1, max(0, int(math.ceil(0.9 * len(recent))) - 1))
        p90 = float(recent[rank])
        floor = min(ADAPTIVE_FLOOR_MIN, base)
        est = max(floor, math.ceil(2.0 * p90 / 60.0))
        return float(min(base, est))

    # ---------- 智能看护：预检 / 脏模拟器 / ACE（v1.10.53） ----------

    def _preflight_task(self, entry: dict, now: float) -> None:
        """启动前预检：前台任务检查 ACE 残留；模拟器任务预检多开设备并清理脏设备。"""
        if entry.get("kind") == SCHED_FG and self.ace_cleanup:
            self._ace_before_fg(entry)
        target = None
        try:
            target = _emu_target_of_entry(entry)
        except Exception:
            target = None
        if target is None:
            try:
                names = parse_proc_names(entry.get("game_process"))
                if names and any(_is_emulator_proc_name(n) for n in names):
                    import automation as _auto
                    idx = _auto.mumu_device_index(
                        str(entry.get("path") or ""), str(entry.get("args") or ""),
                        default=0)
                    target = ("", int(idx))
            except Exception:
                target = None
        if target:
            self._emu_preflight(entry, target)

    def _emu_preflight(self, entry: dict, target) -> None:
        mgr, idx = str(target[0] or ""), int(target[1])
        name = str(entry.get("name") or "")
        dirty = list(self.state.get("emu_dirty") or [])
        if idx in dirty:
            log.write("模拟器预检：MuMu 多开设备 %d 上次关闭失败（异常残留），"
                      "启动任务「%s」前先清理" % (idx, name), "WARN")
            if self._cleanup_dirty_emu(idx, mgr):
                log.write("模拟器预检：MuMu 多开设备 %d 已清理完成，继续启动任务「%s」"
                          % (idx, name))
            else:
                log.write("模拟器预检：MuMu 多开设备 %d 清理未成功，仍继续启动"
                          "（任务可能连接失败，请手动检查模拟器）" % idx, "WARN")
        try:
            online = bool(_emu_port_open(idx))
        except Exception:
            online = False
        if online:
            log.write("模拟器预检：MuMu 多开设备 %d 已在线（adb 端口 %d 已监听）"
                      % (idx, MUMU_ADB_PORT_BASE + MUMU_ADB_PORT_STEP * idx))
        else:
            log.write("模拟器预检：MuMu 多开设备 %d 未运行（由任务自行冷启动）" % idx)

    def _cleanup_dirty_emu(self, idx: int, mgr: str = "") -> bool:
        """清理关闭失败留下的脏 MuMu 设备：核验已停 → 优雅关一次 → 强制结束设备进程。"""
        try:
            import automation as _auto
            manager = str(mgr or "")
            if not manager:
                try:
                    manager = _auto.find_mumu_manager()
                except Exception:
                    manager = ""
            if manager:
                try:
                    st = _auto.mumu_device_state(manager, int(idx))
                except Exception:
                    st = None
                if (st is not None and not st.get("is_process_started")
                        and not st.get("is_android_started")):
                    self._emu_clear_dirty(int(idx))
                    return True
                try:
                    if _auto.shutdown_mumu_device(manager, int(idx)):
                        self._emu_clear_dirty(int(idx))
                        return True
                except Exception:
                    pass
            killed, _msg = _auto.force_close_mumu_device(int(idx), manager)
            if killed:
                self._emu_clear_dirty(int(idx))
                return True
        except Exception:
            pass
        return False

    def _emu_mark_dirty(self, idx: int) -> None:
        d = self.state.get("emu_dirty")
        if not isinstance(d, list):
            d = []
            self.state["emu_dirty"] = d
        if int(idx) not in d:
            d.append(int(idx))

    def _emu_clear_dirty(self, idx: int) -> None:
        d = self.state.get("emu_dirty")
        if isinstance(d, list) and int(idx) in d:
            d.remove(int(idx))

    def _ace_before_fg(self, entry: dict) -> None:
        """前台任务启动前检查 ACE 残留：仍在驻留则再清一次并告警。"""
        try:
            st = _ace_status()
        except Exception:
            return
        running = list(st.get("running") or [])
        if not running:
            return
        name = str(entry.get("name") or "")
        res = _ace_try_stop()
        still = list(res.get("still_running") or [])
        stopped = list(res.get("stopped") or [])
        if still:
            log.write("ACE 残留告警：前台任务「%s」启动前检测到 ACE 反作弊仍在驻留（%s）；"
                      "再次清理后仍运行：%s（%s）。若本任务切前台失败，建议重启电脑"
                      % (name, "、".join(running), "、".join(still),
                         res.get("error") or "停止未生效"), "WARN")
            self._event(kind="session_warn", locked=False,
                        line="ACE 反作弊残留仍在运行（%s），可能拦截前台切换"
                             % "、".join(still))
        elif stopped:
            log.write("ACE 残留清理：前台任务「%s」启动前发现 ACE 仍在驻留（%s），已停止：%s"
                      % (name, "、".join(running), "、".join(stopped)))

    def _ace_after_task(self, entry: dict) -> None:
        """终末地任务结束后 best-effort 清理 ACE 残留，结果写日志。"""
        if not self.ace_cleanup or not _is_endfield_entry(entry):
            return
        try:
            st = _ace_status()
        except Exception:
            return
        running = list(st.get("running") or [])
        if not running:
            return
        res = _ace_try_stop()
        still = list(res.get("still_running") or [])
        stopped = list(res.get("stopped") or [])
        name = str(entry.get("name") or "")
        if still:
            log.write("任务「%s」结束：检测到 ACE 反作弊残留（%s），清理后仍在运行：%s（%s）；"
                      "下一个前台任务启动前会再试并告警"
                      % (name, "、".join(running), "、".join(still),
                         res.get("error") or "停止未生效（可能需管理员权限）"), "WARN")
        else:
            log.write("任务「%s」结束：已清理 ACE 反作弊残留（%s）"
                      % (name, "、".join(stopped or running)))

    def _forensics_async(self, entry: dict) -> None:
        """v1.10.54：失败现场取证放后台守护线程（截屏约 0.1–0.2 秒）——不在主调度
        线程里同步做，避免拖慢失败重跑与下一拍收割；传入条目快照，日志仍走线程
        安全的 log.write，任何异常吞掉不影响队列。"""
        snap = dict(entry or {})

        def _run():
            try:
                self._write_forensics(snap)
            except Exception:
                pass

        try:
            threading.Thread(target=_run, name="dc-forensics", daemon=True).start()
        except Exception:
            pass

    def _write_forensics(self, entry: dict) -> None:
        """失败/超时现场取证：截屏 + 前台窗口 + 可见窗口 + ACE 状态 + 相关进程。"""
        name = str(entry.get("name") or "")
        try:
            shot, err = capture_failshot(entry)
            if shot:
                log.write("任务「%s」现场取证：截屏 %s" % (name, shot))
            else:
                log.write("任务「%s」现场取证：截屏不可用（%s）" % (name, err or "未知原因"))
            import sysprobe
            fg = sysprobe.foreground_info()
            log.write("任务「%s」失败时前台窗口：%s「%s」"
                      % (name, fg.get("exe") or "?", fg.get("title") or ""))
            wins = sysprobe.window_list(8)
            if wins:
                txt = "；".join("%s「%s」" % (w.get("exe") or "?", w.get("title") or "")
                               for w in wins[:8])
                log.write("任务「%s」失败时可见窗口（由前到后）：%s" % (name, txt))
            st = sysprobe.ace_state()
            running = list(st.get("running") or [])
            if running:
                log.write("任务「%s」失败时 ACE 反作弊驻留：%s" % (name, "、".join(running)))
            else:
                log.write("任务「%s」失败时 ACE 反作弊：未检测到驻留" % name)
            keys = {_proc_norm(n) for n in parse_proc_names(entry.get("game_process")) if n}
            counts = {}
            for _pid, _pp, exe in _process_snapshot():
                e = str(exe or "")
                if not e:
                    continue
                if (_proc_norm(e) in keys or _is_emulator_proc_name(e)
                        or "anticheat" in e or e.startswith("ace") or "sguard" in e):
                    counts[e] = counts.get(e, 0) + 1
            if counts:
                log.write("任务「%s」失败时相关进程：%s" % (
                    name, "、".join("%s×%d" % (k, v) for k, v in sorted(counts.items()))))
        except Exception:
            pass

    def _finish_game_names(self, entry: dict) -> list:
        """任务条目的「游戏进程」名（结束判定 / 结束后关闭游戏用）。"""
        return parse_proc_names(entry.get("game_process"))

    def _slot_game_running(self, slot: dict, now: float) -> bool:
        """运行中的任务对应游戏/模拟器实例是否在跑（v1.10.28）。

        模拟器任务能读到目标 MuMu 多开设备时按该设备状态判定（避免把另一台
        多开共用的 MuMuNxDevice.exe 当成自己的）；读不到 / 查询失败回退进程名
        快照。设备状态查询按 _MUMU_STATE_TTL 节流，不会每个 tick 起子进程。"""
        names = slot.get("game_names") or []
        if not names:
            return False
        target = slot.get("emu_target")
        if target:
            if now >= float(slot.get("emu_next") or 0.0):
                slot["emu_next"] = now + _MUMU_STATE_TTL
                started, _ready = _emu_device_flags(target)
                slot["emu_running"] = started
            if slot.get("emu_running") is not None:
                return bool(slot.get("emu_running"))
        try:
            return bool(_any_process_running(names))
        except Exception:
            return False

    def _track_games(self, now: Optional[float] = None) -> None:
        """运行期间标记「游戏/脚本出现过」（结束判定用）。"""
        now = time.time() if now is None else now
        for slot in self.running.values():
            names = slot.get("game_names") or []
            if names and not slot.get("game_seen"):
                try:
                    if self._slot_game_running(slot, now):
                        slot["game_seen"] = True
                except Exception:
                    pass
            try:
                if (slot.get("proc_rc") is None
                        and (now - slot["started_at"]) >= SCRIPT_CONFIRM_SECONDS):
                    slot["script_seen"] = True
            except Exception:
                pass

    def _wait_tree_gone(self, tree, timeout: float = 2.5) -> set:
        """等进程树里的 PID 从系统进程表消失；返回超时后仍残留的 PID 集合。

        v1.10.24：taskkill /F 返回时目标可能还没从快照里消失（此前立刻查快照
        导致误报「仍有残留 PID」）；这里轮询，真残留才报。"""
        tree = {int(p) for p in (tree or []) if p}
        if not tree:
            return set()
        deadline = time.time() + max(0.0, float(timeout))
        while True:
            left = {p for p, _pp, _e in _process_snapshot()} & tree
            if not left or time.time() >= deadline:
                return left
            time.sleep(0.15)

    def _close_task_script(self, slot: dict) -> None:
        """任务结束后关闭本次启动的脚本进程树（v1.10.21；v1.10.24 加固）。

        - 只针对本次启动的 PID 及其子孙，避免误杀并发运行的其他同名脚本实例；
        - 主进程已退出但后代还活着（如启动器退出、子进程留守）也要按父 PID
          关系找出来逐个结束；
        - 结束命令发出后轮询等待进程真正消失（最多 2.5 秒），仍有残留再补杀
          一轮；两轮后还在才写「仍有残留 PID」告警。
        """
        pid = int(getattr(slot.get("proc"), "pid", 0) or 0)
        if pid <= 0:
            return
        name = str(slot["entry"].get("name") or "")
        try:
            proc_alive = (slot["proc"].poll() is None)
        except Exception:
            proc_alive = True
        snap = _process_snapshot()
        alive = {p for p, _pp, _e in snap}
        # 无论主进程是否还在都按父 PID 关系展开后代（父退出后子进程的 ppid
        # 仍是原 PID，快照里还能连上）
        tree_all = _pids_with_descendants([pid]) if snap else {pid}
        tree = (tree_all & alive) or set()
        if not proc_alive and not tree:
            return          # 主进程与后代都已自行退出，无需处理
        if pid in alive:
            try:
                self._kill(pid)          # taskkill /T /F：连同当前后代一起结束
            except Exception:
                pass
        # 后代残留（主进程已退出、/T 带不到；或 /T 执行时新挂上的子进程）：补杀
        for d in sorted(tree - {pid}):
            try:
                self._kill(d)
            except Exception:
                pass
        if not tree:
            # 进程对象还在但快照暂看不到（或单测里的假进程）：也发一次结束指令
            try:
                self._kill(pid)
            except Exception:
                pass
        wait_set = set(tree_all) | {pid}
        left = self._wait_tree_gone(wait_set, KILL_WAIT_SECONDS)
        if left:
            # 再补杀一轮
            if pid in left:
                try:
                    self._kill(pid)
                except Exception:
                    pass
            for d in sorted(left - {pid}):
                try:
                    self._kill(d)
                except Exception:
                    pass
            left = self._wait_tree_gone(left, KILL_WAIT_SECONDS)
        if left:
            log.write("任务「%s」关闭脚本进程树后仍有残留 PID：%s"
                      % (name, ",".join(str(p) for p in sorted(left))), "WARN")
        else:
            log.write("任务「%s」已关闭脚本进程（PID=%s）" % (name, pid))

    def _close_task_game(self, entry: dict) -> None:
        """任务结束（任何情况：完成/失败/超时/停止/重跑前）后关闭游戏（v1.10.19）。

        - 非模拟器的游戏进程名（PC 游戏，如 YuanShen.exe）：按进程名结束；
        - 模拟器进程名（MuMuNxDevice.exe 这类多开共用同名，按名杀会连坐所有
          设备）：读 M9A 实例配置的 EmulatorMultiInstanceNumber（多开号）→
          MuMuManager control --vmindex N shutdown 精确关闭对应设备，并用
          info --vmindex N 核验确实停止（v1.10.21：失败重试并记录日志）。
        """
        names = self._finish_game_names(entry)
        if not names:
            return
        pc = [n for n in names if not _is_emulator_proc_name(n)]
        emu = [n for n in names if _is_emulator_proc_name(n)]
        name = str(entry.get("name") or "")
        if pc:
            try:
                # v1.10.51：pc 里可能有通配/正则（如 Game*.exe / re:^Game），
                # 先解析成当前在跑的真实 exe 名再交给 taskkill
                targets = _resolve_proc_targets(pc) if any(
                    _is_proc_pattern(x) for x in pc) else pc
                killed = kill_game_names(targets)
            except Exception:
                killed = []
            if killed:
                log.write("任务「%s」已关闭游戏进程：%s" % (name, ",".join(killed)))
        if emu:
            try:
                import automation
                target = automation.mumu_close_target(
                    str(entry.get("path") or ""), str(entry.get("args") or ""))
                if target:
                    mgr, idx = target[0], int(target[1])
                    ok = automation.shutdown_mumu_device(mgr, idx)
                    if not ok:
                        # v1.10.53：兜底①状态核验（设备其实已停）→ 兜底②强制结束该设备进程
                        st = None
                        try:
                            st = automation.mumu_device_state(mgr, idx)
                        except Exception:
                            st = None
                        if (st is not None and not st.get("is_process_started")
                                and not st.get("is_android_started")):
                            ok = True
                            log.write("任务「%s」MuMu 设备已处于停止状态（多开号 %d，核验通过）"
                                      % (name, idx))
                        else:
                            try:
                                forced, fmsg = automation.force_close_mumu_device(idx, mgr)
                            except Exception as fe:
                                forced, fmsg = False, str(fe)
                            if forced:
                                ok = True
                                log.write("任务「%s」关闭 MuMu 设备失败 → 兜底强制结束该设备进程"
                                          "（多开号 %d）：%s" % (name, idx, fmsg), "WARN")
                            else:
                                log.write("任务「%s」兜底强制结束 MuMu 设备也失败（多开号 %d）：%s"
                                          % (name, idx, fmsg), "WARN")
                    if ok:
                        self._emu_clear_dirty(idx)
                        log.write("任务「%s」已关闭 MuMu 设备：多开号 %d" % (name, idx))
                    else:
                        self._emu_mark_dirty(idx)
                        log.write("任务「%s」关闭 MuMu 设备失败：多开号 %d，已标记该设备为异常"
                                  "（下次使用前先清理），请手动检查" % (name, idx), "WARN")
                else:
                    log.write("任务「%s」未找到 MuMuManager，无法关闭模拟器设备"
                              % name, "WARN")
            except Exception as e:
                log.write("任务「%s」关闭 MuMu 设备异常：%s" % (name, e), "WARN")

    def _judge_finish(self, slot: dict, rc, elapsed: float,
                      now: Optional[float] = None) -> Tuple[str, str]:
        """按结束判定口径判断任务是否该结束（与队列执行判定一致）。

        返回 ("run"|"done"|"fail", 说明)。三种口径：
          script_closed           脚本/任务进程退出即完成（返回码非 0 → 失败）；
          game_closed             盯游戏进程：运行中→退出即完成（至少运行过 5 秒）；
          game_or_script_closed   两者任一满足即完成（游戏退出即完成；脚本退出时按
                                  返回码判，非 0 → 失败，v1.10.51 起非零返回码不再
                                  被「游戏出现过」掩盖成完成）。
        未填游戏进程名时 game_closed / game_or_script_closed 退化为 script_closed。
        v1.10.28：模拟器游戏若读得到目标 MuMu 多开设备，按该设备状态判在跑
        （不再被另一台多开共用的模拟器进程名误判）。
        v1.10.51：非零返回码统一判失败（此前仅在存活不足 STARTUP_FAIL_SECONDS 时
        判失败，MAA 这类启动几秒后才异常退出的会被记成「完成」导致假完成）。
        """
        now = time.time() if now is None else now
        entry = slot["entry"]
        names = slot.get("game_names") or []
        proc_rc = slot.get("proc_rc")
        script_alive = (rc is None)
        game_running = False
        if names:
            try:
                game_running = bool(self._slot_game_running(slot, now))
            except Exception:
                game_running = False
            if game_running:
                slot["game_seen"] = True
        if script_alive and elapsed >= SCRIPT_CONFIRM_SECONDS:
            slot["script_seen"] = True
        seen_game = bool(slot.get("game_seen"))
        fm = self.finish_mode
        if fm in ("game_closed", "game_or_script_closed") and not names:
            fm = "script_closed"

        def _script_result() -> Tuple[str, str]:
            if script_alive or proc_rc is None:
                return "run", ""
            if proc_rc != 0:
                # v1.10.51：非零返回码一律失败；秒退与运行一段时间后异常退出分开写清
                if elapsed < STARTUP_FAIL_SECONDS:
                    return "fail", "启动后立即退出（返回码 %s）" % proc_rc
                return "fail", "脚本异常退出（返回码 %s，运行 %d 秒）" % (
                    proc_rc, int(max(0, elapsed)))
            return "done", "脚本进程已退出，判定完成"

        if fm == "script_closed":
            return _script_result() if not script_alive else ("run", "")
        gp_txt = str(entry.get("game_process") or "").strip()
        if fm == "game_closed":
            if seen_game and not game_running and elapsed >= GAME_DWELL_SECONDS:
                return "done", "游戏进程已退出（%s），判定完成" % gp_txt
            if not game_running and not script_alive:
                if proc_rc not in (None, 0):
                    # v1.10.51：非零返回码统一失败（不再只在秒退窗口内判失败）
                    act, txt = _script_result()
                    return act, txt
                if not seen_game and elapsed >= GAME_DWELL_SECONDS:
                    return "done", "未发现游戏进程 %s 且脚本已退出，判定完成" % gp_txt
            return "run", ""
        # game_or_script_closed
        if names and seen_game and not game_running and elapsed >= GAME_DWELL_SECONDS:
            return "done", "游戏进程已退出（%s），判定完成" % gp_txt
        if not script_alive:
            # v1.10.51：脚本非零返回码不再被 game_seen 掩盖——只有返回码 0 才判完成；
            # 游戏确实在跑 / 出现过只影响「是否判完成」的老说法取消，统一按返回码失败。
            return _script_result()
        return "run", ""

    def _complete(self, slot: dict, now: float, rc=None, timeout: bool = False,
                  ok: Optional[bool] = None, detail: str = "") -> None:
        entry = slot["entry"]
        self.running.pop(entry["item_id"], None)
        elapsed = max(0, int(now - slot["started_at"]))
        entry["ended_at"] = format_time(now)
        entry["elapsed_sec"] = elapsed
        now_txt = format_time(now)
        self._close_task_script(slot)
        self._close_task_game(entry)
        # v1.10.53：任务结束（任何结果）后做一次 ACE 残留检查/清理（只对终末地生效）
        if self.ace_cleanup:
            try:
                self._ace_after_task(entry)
            except Exception:
                pass
        # v1.10.44：先把输出末尾读出来（仅失败时保留），临时文件无论成败都删掉
        proc = slot.get("proc")
        tail = "" if ok else read_output_tail(proc)
        cleanup_output_tail(proc)
        if timeout:
            detail = "超时（%g 分钟），已强杀进程树" % slot["timeout_min"]
            log.write("任务「%s」超时（%g 分钟），已强杀进程树"
                      % (entry["name"], slot["timeout_min"]), "ERROR")
            self._on_failure(entry, now_txt, "timeout", detail, tail=tail)
            return
        if ok:
            entry["status"] = "done"
            entry["detail"] = detail or "完成"
            entry.pop("output_tail", None)
            # v1.10.53：记录成功耗时（自适应超时用，保留最近 20 次）
            try:
                prev = item_state(self.state, entry["item_id"]).get("durations") or []
                durs = [int(x) for x in prev][-(DURATION_HISTORY_MAX - 1):]
                durs.append(int(elapsed))
            except Exception:
                durs = []
            extra = {"durations": durs} if durs else {}
            set_item_state(self.state, entry["item_id"], last_success=now_txt,
                           fail_count=0, last_status="done", last_output_tail="",
                           **extra)
            log.write("任务「%s」完成：%s，用时 %d 秒"
                      % (entry["name"], entry["detail"], elapsed))
            self._entry_ev(entry)
            self._save()
            return
        detail = detail or ("退出码 %s" % (rc if rc is not None else "?"))
        log.write("任务「%s」失败：%s" % (entry["name"], detail), "ERROR")
        self._on_failure(entry, now_txt, "failed", detail, tail=tail)

    def _on_failure(self, entry: dict, now_txt: str, status: str, detail: str,
                    tail: str = "") -> None:
        iid = entry["item_id"]
        # v1.10.53：失败/超时现场取证（截屏 + 前台窗口 + ACE 状态 + 相关进程）
        if self.failshot:
            try:
                self._forensics_async(entry)
            except Exception:
                pass
        cur = item_state(self.state, iid)
        extra_state = {"last_output_tail": tail} if tail else {}
        set_item_state(self.state, iid, last_failure=now_txt,
                       fail_count=int(cur.get("fail_count", 0)) + 1,
                       last_status=status, **extra_state)
        if tail:
            entry["output_tail"] = tail
            log.write("任务「%s」输出末尾（最后 %d 行）：\n%s"
                      % (entry["name"], TAIL_LINES, tail), "ERROR")
        retries_used = max(0, int(entry.get("attempt", 0)) - 1)
        if (retries_used < self.max_retries
                and not entry.get("extra_retry")
                and not entry.get("no_retry")):
            entry["status"] = "pending"
            wait = int(round(self.retry_delay))
            entry["retry_after"] = time.time() + self.retry_delay
            if wait > 0:
                entry["detail"] = "%s · 已排队重跑（第 %d 次重跑，等待 %d 秒后启动）" % (
                    detail, retries_used + 1, wait)
            else:
                entry["detail"] = "%s · 已排队重跑（第 %d 次重跑）" % (
                    detail, retries_used + 1)
            self.pending.append(entry)          # 尾部重排
            log.write("任务「%s」%s，%s重跑（第 %d/%d 次重跑）"
                      % (entry["name"], detail,
                         ("等待 %d 秒后" % wait) if wait > 0 else "立即",
                         retries_used + 1, self.max_retries), "WARN")
            self._entry_ev(entry)
        else:
            entry["status"] = status
            if entry.get("no_retry"):
                extra = "（WeGame 需要重新登录，不自动重跑）" if "WeGame" in detail \
                    else "（不自动重跑）"
            elif entry.get("extra_retry"):
                extra = "（日志检查未完成的补跑仍失败，不再重试）"
            elif self.max_retries:
                extra = "（已达重跑上限 %d 次，失败待处理）" % self.max_retries
            else:
                extra = "（未开启重跑，失败待处理）"
            entry["detail"] = detail + extra
            log.write("任务「%s」失败：%s，不再重跑" % (entry["name"], entry["detail"]), "ERROR")
            self._entry_ev(entry)
        self._save()

    def _stop(self, now: float) -> None:
        reason = str(getattr(self, "stop_reason", "") or "用户停止").strip() or "用户停止"
        if reason == "用户停止":
            log.write("收到停止请求：强杀运行中的任务，未执行的任务记为失败（不自动重跑）", "WARN")
        else:
            log.write("收到停止请求（%s）：强杀运行中的任务，未执行的任务记为失败"
                      "（不自动重跑）" % reason, "WARN")
        now_txt = format_time(now)
        for iid, slot in list(self.running.items()):
            entry = slot["entry"]
            self._close_task_script(slot)
            try:
                slot["proc"].wait(timeout=2)
            except Exception:
                pass
            tail = read_output_tail(slot["proc"])
            cleanup_output_tail(slot["proc"])
            entry["ended_at"] = now_txt
            entry["elapsed_sec"] = max(0, int(now - slot["started_at"]))
            entry["status"] = "failed"
            entry["detail"] = "%s（强杀进程树）" % reason
            self._close_task_game(entry)
            if self.ace_cleanup:
                try:
                    self._ace_after_task(entry)
                except Exception:
                    pass
            cur = item_state(self.state, iid)
            extra_state = {"last_output_tail": tail} if tail else {}
            set_item_state(self.state, iid, last_failure=now_txt,
                           fail_count=int(cur.get("fail_count", 0)) + 1,
                           last_status="failed", **extra_state)
            log.write("任务「%s」被%s强杀（记失败，本次不重跑）" % (entry["name"], reason), "WARN")
            if tail:
                entry["output_tail"] = tail
                log.write("任务「%s」输出末尾（最后 %d 行）：\n%s"
                          % (entry["name"], TAIL_LINES, tail), "WARN")
            self._entry_ev(entry)
        self.running.clear()
        for entry in self.pending:
            entry["status"] = "failed"
            entry["detail"] = "未执行：%s" % reason
            entry["ended_at"] = now_txt
            log.write("任务「%s」未执行：%s（本次列表记失败，不写持久失败记录）"
                      % (entry["name"], reason), "WARN")
            self._entry_ev(entry)
        self.pending.clear()
        self._finish(now, stopped=True)

    def _finish(self, now: float, stopped: bool = False) -> None:
        if stopped:
            self.status = "stopped"
        else:
            bad = any(e.get("status") in ("failed", "timeout") for e in self.entries)
            self.status = "failed" if bad else "done"
        self.last_run["ended_at"] = format_time(now)
        self.last_run["status"] = self.status
        self.last_run["entries"] = [dict(e) for e in self.entries]
        self._save()
        n_done = sum(1 for e in self.entries if e.get("status") == "done")
        n_bad = sum(1 for e in self.entries if e.get("status") in ("failed", "timeout"))
        log.write("===== 队列执行结束（%s）：%s，完成 %d，失败/超时 %d，共 %d 项 ====="
                  % (self.run_id,
                     {"done": "全部成功", "failed": "有失败",
                      "stopped": "已停止"}.get(self.status, self.status),
                     n_done, n_bad, len(self.entries)))
        self._event(kind="run_done", run_id=self.run_id, status=self.status,
                    last_run=self.last_run)
