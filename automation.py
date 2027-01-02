# -*- coding: utf-8 -*-
"""自动化程序库、通知与运行日志引擎。

程序库配置存在 config.json 的 "automation.programs" 段；每次单独运行写
cache_dir()/automation_logs/auto-YYYYMMDD.log（最多保留 7 天）。
通知渠道与钉钉凭据在设置页集中配置：
- 统一配置：自动化与日常检查共用 core.get_notify_channels() 与日常钉钉凭据；
- 分别设置：由 automation.notify.channels 与独立凭据决定，未填独立 Webhook
  且 dingtalk_source 为 daily 时沿用日常检查的钉钉机器人。

队列执行的调度与运行由 queue_engine.py / queue_page.py 负责。
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from typing import List, Optional, Tuple

import core
import shortcut

CREATE_NO_WINDOW = 0x08000000
LOG_KEEP_DAYS = 7            # 运行日志保留天数（最多保留 7 天）
PROC_APPEAR_GRACE = 120      # exit 判定 + 进程名跟踪：等进程出现的宽限秒数
GAME_DWELL_SECONDS = 5.0     # 游戏/脚本关闭判定：目标至少运行过该秒数后才认「已关闭」
STARTUP_EXIT_GRACE = 4.0     # 脚本/游戏类判定：启动进程 0 码快退后，最多再观察该秒数确认无接管进程
SCRIPT_CONFIRM_SECONDS = 0.3  # 启动进程至少存活过该秒数，才算「真的跑起来过」（区分秒退崩溃）
STARTUP_FAIL_SECONDS = 1.5    # 启动进程实际存活不足该秒且返回码非 0、无残留进程 → 判启动失败
STEP_DELAY_DEFAULT = 10      # 参考 ScriptChainer：每步结束后等 10 秒再开下一步
STEP_DELAY_MAX = 600

FINISH_CHOICES = ("script_closed", "game_closed",
                  "game_or_script_closed", "window", "log", "fixed")
FINISH_HINT = {
    "script_closed": "脚本/程序进程退出即算完成，不看返回码；适合跑完自己退出的程序。",
    "game_closed": "盯「游戏进程名」：游戏进程从运行变为退出即完成（如启动游戏更新）。",
    "game_or_script_closed": "同时盯「游戏进程名」与脚本进程，任意一方退出即完成；"
                             "常用于 MFAA：任务结束关闭模拟器即视为完成。",
    "window": "等待窗口出现后再关闭即完成。",
    "log": "外部日志文件或程序输出出现指定标记即完成。",
    "fixed": "固定等待设定时长后完成（期间程序可继续在后台运行）。",
}
GAME_FINISH = ("game_closed", "game_or_script_closed")
SCRIPT_CLOSE_FINISH = ("script_closed", "game_or_script_closed", "game_closed")


FINISH_DESC = {
    "script_closed": "脚本进程退出",
    "game_closed": "游戏进程退出",
    "game_or_script_closed": "游戏或脚本进程退出",
    "window": "窗口关闭",
    "log": "日志出现标记",
    "fixed": "固定时长",
}
GAME_FINISH = ("game_closed", "game_or_script_closed")
SCRIPT_CLOSE_FINISH = ("script_closed", "game_or_script_closed", "game_closed")


def split_names(raw) -> list[str]:
    """把「A.exe,B.exe」/「A.exe，B.exe」拆成进程名列表（去空、去空白）。"""
    if isinstance(raw, (list, tuple)):
        parts = [str(x or "") for x in raw]
    else:
        parts = str(raw or "").replace("，", ",").split(",")
    return [n.strip() for n in parts if n.strip()]
TYPE_CHOICES = ("exe", "python", "bat")
TYPE_DESC = {"exe": "程序/快捷方式", "python": "Python 脚本", "bat": "批处理"}


def automation_cfg(cfg: dict) -> dict:
    """取/补齐主配置里的 automation 段（程序库与通知共用）。"""
    a = cfg.get("automation")
    if not isinstance(a, dict):
        a = {}
        cfg["automation"] = a
    a.setdefault("action_done", "none")       # none | shutdown | sleep
    a.setdefault("shutdown_delay", 60)
    a.setdefault("log_cleanup", False)        # 旧日志清理总开关（v1.10.48）
    return a


# ---------------------------------------------------------------- 程序库（v1.10.0）

# v1.10.56：程序库优先级（队列任务引用程序时继承；低优先级仅当无高/中可跑时才启动）
PRIORITY_CHOICES = ("high", "medium", "low")
PRIORITY_DESC = {"high": "高", "medium": "中", "low": "低"}
PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}
_PRIORITY_ALIAS = {
    "high": "high", "h": "high", "高": "high",
    "medium": "medium", "med": "medium", "mid": "medium", "normal": "medium", "中": "medium",
    "low": "low", "l": "low", "低": "low",
}


def norm_priority(v) -> str:
    """优先级规范化：兼容中英文/大小写，非法值回退 medium。"""
    return _PRIORITY_ALIAS.get(str(v or "").strip().lower(), "medium")


def _prog_norm(d: dict) -> dict:
    """程序库条目规范化：name 必填非空，type 合法化，字符串全部 strip。

    game_process（v1.10.11）：该程序启动的游戏 / 模拟器进程名（如 MuMuNxDevice.exe），
    用户手动填写；非空时导入队列执行会自动打前台（特殊）标签逐个运行，避免并发抢占模拟器。
    """
    name = str(d.get("name") or "").strip()
    path = str(d.get("path") or "").strip()
    t = str(d.get("type") or "exe").strip()
    if t not in TYPE_CHOICES:
        t = "exe"
    return {"name": name, "path": path, "args": str(d.get("args") or "").strip(),
            "type": t,
            "interpreter": str(d.get("interpreter") or "").strip(),
            "game_process": str(d.get("game_process") or "").strip(),
            "priority": norm_priority(d.get("priority")),
            "log_cleanup": bool(d.get("log_cleanup"))}


def get_programs(cfg: dict) -> list[dict]:
    """自动化程序库：去重（同名留最后一个）、丢掉缺名字/路径的脏条目。"""
    a = automation_cfg(cfg)
    raw = a.get("programs")
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for d in raw:
        if not isinstance(d, dict):
            continue
        p = _prog_norm(d)
        if not p["name"] or not p["path"]:
            continue
        if p["name"] in seen:
            out = [x for x in out if x["name"] != p["name"]]
        out.append(p)
        seen.add(p["name"])
    return out


def upsert_program(cfg: dict, name: str, path: str, args: str = "",
                   type_: str = "exe", interpreter: str = "",
                   game_process: str = "", log_cleanup: bool = False,
                   priority: str = "medium") -> bool:
    """添加/覆盖一个程序（按名称唯一）；name/path 为空返回 False。"""
    name = str(name or "").strip()
    path = str(path or "").strip()
    if not name or not path:
        return False
    a = automation_cfg(cfg)
    progs = a.get("programs") if isinstance(a.get("programs"), list) else []
    progs = [d for d in progs if not (isinstance(d, dict)
                                      and str(d.get("name") or "").strip() == name)]
    progs.append(_prog_norm({"name": name, "path": path, "args": args,
                             "type": type_, "interpreter": interpreter,
                             "game_process": game_process,
                             "priority": priority,
                             "log_cleanup": log_cleanup}))
    a["programs"] = progs
    return True


# 内置模拟器进程特征（v1.10.13）：游戏进程名匹配任意片段 → 模拟器类 → 后台
EMULATOR_PROC_PATTERNS = (
    "mumu", "nemu", "nxdevice",          # MuMu
    "ldplayer", "dnplayer", "ldbox",     # 雷电
    "nox",                                # 夜神
    "bluestacks", "hd-player", "hdplayer",  # BlueStacks
    "memu", "memuheadless",               # 逍遥
    "txgameassistant", "aow_exe", "gameassist",  # 腾讯手游助手
    "emulator", "leidian", "xiaoyao", "wangyi",  # 通用词与中文拼音
)


def is_emulator_process(game_process: str) -> bool:
    """判断游戏进程名是否为模拟器类（内置名单子串匹配，大小写不敏感）。"""
    low = str(game_process or "").strip().lower()
    if not low:
        return False
    return any(pat in low for pat in EMULATOR_PROC_PATTERNS)


def infer_game_processes(cfg: dict) -> dict[str, str]:
    """从历史配置推断各程序的游戏进程名（v1.10.13）。

    链步骤的「游戏进程名」判定字段（game_process_name，可逗号分隔多个）：
    程序步骤启用且填了该字段 → 记为该程序的游戏进程；按 路径 → 名称 匹配
    程序库条目，同名程序取先出现的链。返回 {程序名: 游戏进程名}。
    """
    progs = get_programs(cfg)
    by_path: dict[str, str] = {}
    for p in progs:
        low = str(p.get("path") or "").strip().lower()
        if low:
            by_path.setdefault(os.path.normcase(low), p["name"])
    out: dict[str, str] = {}
    for c in automation_cfg(cfg).get("chains") or []:
        if not isinstance(c, dict):
            continue
        for s in (c.get("steps") or []):
            if not isinstance(s, dict) or not s.get("enabled", True):
                continue
            if s.get("type") == "wait":
                continue
            gp = str(s.get("game_process_name") or "").strip()
            if not gp:
                continue
            name = str(s.get("name") or "").strip()
            low = os.path.normcase(str(s.get("path") or "").strip().lower())
            prog_name = by_path.get(low) or next(
                (p["name"] for p in progs if p["name"] == name), "")
            if prog_name and prog_name not in out:
                out[prog_name] = gp
    return out


def backfill_game_processes(cfg: dict) -> int:
    """把链步骤推断出的游戏进程名补进程序库条目（v1.10.14）。

    只填「未填写」的条目：手动填写过的保持不变；链里也推断不出的不动。
    返回补填的条目数。
    """
    inferred = infer_game_processes(cfg)
    if not inferred:
        return 0
    a = automation_cfg(cfg)
    progs = a.get("programs") if isinstance(a.get("programs"), list) else []
    n = 0
    for d in progs:
        if not isinstance(d, dict):
            continue
        name = str(d.get("name") or "").strip()
        if (name and name in inferred
                and not str(d.get("game_process") or "").strip()):
            d["game_process"] = inferred[name]
            n += 1
    return n


# 内置运行状态标签 id（与 queue_engine 对应；此处不 import queue_engine 保持分层）
_QUEUE_TAG_FG = "tag_foreground"
_QUEUE_TAG_BG = "tag_background"


def retag_queue_items(cfg: dict) -> int:
    """按「模拟器进程 → 后台、其余 → 前台」刷新已有队列任务的运行状态
    标签（v1.10.14 一次性迁移）。

    只处理当前标签仅含内置前台/后台的任务：打了「单独运行」或自定义标签、
    以及未打标签（按前台处理）的任务一律不动。判定依据 = 关联程序条目的
    game_process（未填时回退链推断）；游戏进程为空 → 前台。返回改动条数。
    """
    q = cfg.get("queue") if isinstance(cfg.get("queue"), dict) else None
    if not q:
        return 0
    items = q.get("items") if isinstance(q.get("items"), list) else []
    progs = {p["name"]: p for p in get_programs(cfg)}
    gp_map = infer_game_processes(cfg)
    n = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        tags = it.get("tags") if isinstance(it.get("tags"), list) else []
        tset = {t for t in tags if isinstance(t, str)}
        if not tset or not tset <= {_QUEUE_TAG_FG, _QUEUE_TAG_BG}:
            continue
        pname = str(it.get("program") or "").strip()
        gp = ""
        if pname:
            gp = str((progs.get(pname) or {}).get("game_process") or "").strip()
            if not gp:
                gp = str(gp_map.get(pname) or "").strip()
        if not gp:
            gp = str(gp_map.get(str(it.get("name") or "").strip()) or "").strip()
        want = _QUEUE_TAG_BG if is_emulator_process(gp) else _QUEUE_TAG_FG
        if tset != {want}:
            it["tags"] = [want]
            n += 1
    return n


def sync_program_from_queue(cfg: dict, name: str, path: str, args: str,
                            type_: str) -> bool:
    """队列任务改动写回程序库（v1.10.12 双向同步）：
    更新指定条目的 path / args / 类型；game_process 与解释器保持不变。
    py 类型映射回程序库的 python/py 原值；条目不存在返回 False。"""
    name = str(name or "").strip()
    if not name:
        return False
    a = automation_cfg(cfg)
    progs = a.get("programs") if isinstance(a.get("programs"), list) else []
    for d in progs:
        if not (isinstance(d, dict)
                and str(d.get("name") or "").strip() == name):
            continue
        if str(path or "").strip():
            d["path"] = str(path).strip()
        d["args"] = str(args or "").strip()
        t = str(type_ or "").strip()
        if t == "py":
            cur = str(d.get("type") or "").strip()
            if cur not in ("python", "py"):
                d["type"] = "python"
            # 库里本来就是 python/py：保持原值
        elif t in ("exe", "bat"):
            d["type"] = t
        return True
    return False


def infer_refresh_times(cfg: dict) -> dict[str, str]:
    """推断各程序的每日刷新时刻（v1.10.12）。

    规则：先以 core.DAILY_REFRESH_TIMES（联网核实的常见二游官方日常刷新时间）
    为默认表；链里「等到每天 HH:MM」等待步骤之后的程序步骤只补充表外程序，
    避免历史等待时刻覆盖官方刷新点；名称含「周期」或「更新」的除外，
    同名程序取先出现的链。
    返回 {程序名: "HH:MM"}。
    """
    progs = get_programs(cfg)
    by_path: dict[str, str] = {}
    for p in progs:
        low = str(p.get("path") or "").strip().lower()
        if low:
            by_path.setdefault(os.path.normcase(low), p["name"])
    out: dict[str, str] = dict(core.DAILY_REFRESH_TIMES)
    for c in automation_cfg(cfg).get("chains") or []:
        if not isinstance(c, dict):
            continue
        anchor = ""
        for s in (c.get("steps") or []):
            if not isinstance(s, dict) or not s.get("enabled", True):
                continue
            if s.get("type") == "wait":
                m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$",
                             str(s.get("args") or ""))
                if m:
                    anchor = "%02d:%02d" % (int(m.group(1)), int(m.group(2)))
                continue
            name = str(s.get("name") or "").strip()
            if not anchor or not name:
                continue
            if "周期" in name or "更新" in name:
                continue
            low = os.path.normcase(str(s.get("path") or "").strip().lower())
            prog_name = by_path.get(low) or next(
                (p["name"] for p in progs if p["name"] == name), "")
            if prog_name and prog_name not in out:
                out[prog_name] = anchor
    return out


def delete_program(cfg: dict, name: str) -> int:
    """删除程序；返回删除的条数。"""
    a = automation_cfg(cfg)
    progs = a.get("programs") if isinstance(a.get("programs"), list) else []
    keep = [d for d in progs if not (isinstance(d, dict)
                                     and str(d.get("name") or "").strip() == str(name or "").strip())]
    removed = len(progs) - len(keep)
    if removed:
        a["programs"] = keep
    return removed


# ---------------------------------------------------------------- 旧日志清理（v1.10.48）

LOG_CLEANUP_PREFIXES = ("onerror", "cap")   # 报错转储 / 截图产物文件名前缀（大小写不敏感）


def log_cleanup_enabled(cfg: dict) -> bool:
    """总开关：automation.log_cleanup；真正清理还需要程序条目自己勾选。"""
    return bool(automation_cfg(cfg).get("log_cleanup"))


def set_log_cleanup_enabled(cfg: dict, on: bool) -> None:
    automation_cfg(cfg)["log_cleanup"] = bool(on)


def cleanup_program_dirs(prog: dict) -> str:
    """程序条目对应的清理根目录：路径是文件取所在目录，是目录取本身。"""
    path = str(prog.get("path") or "").strip()
    if not path:
        return ""
    return path if os.path.isdir(path) else (os.path.dirname(path) or "")


def _cleanup_stale(path: str, today: str) -> bool:
    """旧 = 文件修改日期（本地时区）不是今天。"""
    try:
        m = time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(path)))
    except OSError:
        return False
    return m != today


def _prune_stale_dir(path: str, today: str, count: list, errors: list,
                     depth: int = 0) -> None:
    """清理 onerror* / cap* 这类产物文件夹：删除其中所有旧文件（递归），
    全空后顺手把空目录也删掉；今天的文件一律保留。depth 防符号环。"""
    if depth > 6:
        return
    try:
        names = os.listdir(path)
    except OSError as exc:
        errors.append("%s: %s" % (path, exc))
        return
    empty = True
    for n in names:
        full = os.path.join(path, n)
        if os.path.isdir(full):
            _prune_stale_dir(full, today, count, errors, depth + 1)
            if os.path.isdir(full) and os.listdir(full):
                empty = False
            continue
        if not _cleanup_stale(full, today):
            empty = False
            continue
        try:
            os.remove(full)
            count[0] += 1
        except OSError as exc:
            errors.append("%s: %s" % (full, exc))
            empty = False
    if empty:
        try:
            os.rmdir(path)
        except OSError:
            pass


def cleanup_old_logs(cfg: dict, now: Optional[float] = None) -> dict:
    """删除勾选程序的旧日志（v1.10.48；v1.10.58 增强产物文件夹）。

    总开关开启时，对勾选了 ``log_cleanup`` 的程序：在其根目录与全局日志
    文件夹（logs / log / debug 等）顶层，删除修改日期不是今天的
    .log 文件与 onerror* / cap* 文件；``onerror*`` / ``cap*`` 文件夹
    （报错转储 / 截图目录）递归清理其中的旧文件并顺手移除空目录；
    只动这些产物，不碰配置与今天的日志。返回 {"skipped", "count", "dirs", "errors"}。
    """
    if not log_cleanup_enabled(cfg):
        return {"skipped": True, "count": 0, "dirs": [], "errors": []}
    now = time.time() if now is None else now
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    folders = core.get_log_folders(cfg)
    seen: set = set()
    dirs: list = []
    for p in get_programs(cfg):
        if not p.get("log_cleanup"):
            continue
        d = cleanup_program_dirs(p)
        key = os.path.normcase(d)
        if not d or key in seen:
            continue
        seen.add(key)
        dirs.append(d)
    counter = [0]
    errors: list = []
    for d in dirs:
        try:
            root_names = os.listdir(d)
        except OSError as exc:
            errors.append("%s: %s" % (d, exc))
            continue
        # 程序根目录顶层的 onerror* / cap* / *.log 一并纳入候选
        # （框架常把报错转储与截图直接写在根目录；最终仍由名称规则过滤）
        cands: list = [os.path.join(d, n) for n in root_names]
        for name in folders:
            if name.startswith("."):
                continue               # ".log" 条目：根目录 *.log 已在上面覆盖
            base = os.path.join(d, name)
            if not os.path.isdir(base):
                continue
            try:
                names = os.listdir(base)
            except OSError as exc:
                errors.append("%s: %s" % (base, exc))
                continue
            cands.extend(os.path.join(base, n) for n in names)
        for full in dict.fromkeys(cands):
            low = os.path.basename(full).lower()
            is_dir = os.path.isdir(full)
            is_file = os.path.isfile(full)
            if not (low.startswith(LOG_CLEANUP_PREFIXES)
                    or (is_file and low.endswith(".log"))):
                continue
            # v1.10.58：onerror* / cap* 产物文件夹整体递归清理
            if is_dir and low.startswith(LOG_CLEANUP_PREFIXES):
                _prune_stale_dir(full, today, counter, errors)
                continue
            if not is_file:
                continue               # 其它子文件夹与目录一律不动
            if not _cleanup_stale(full, today):
                continue
            try:
                os.remove(full)
                counter[0] += 1
            except OSError as exc:
                errors.append("%s: %s" % (full, exc))
    return {"skipped": False, "count": counter[0], "dirs": dirs, "errors": errors}


def maybe_daily_log_cleanup(cfg: dict, now: Optional[float] = None) -> Optional[dict]:
    """每日自动清理（v1.10.58）：总开关开启时每天执行一次旧日志清理。

    记录在 ``automation.log_cleanup_last_date``（本地日期）；日期变化即触发，
    与「检查 / 队列执行前清理」互相独立、共享同一套清理结果。
    返回清理结果 dict；总开关关闭或今天已清过返回 None（调用方据此落盘）。
    """
    if not log_cleanup_enabled(cfg):
        return None
    now = time.time() if now is None else now
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    ac = automation_cfg(cfg)
    if ac.get("log_cleanup_last_date") == today:
        return None
    ac["log_cleanup_last_date"] = today
    r = cleanup_old_logs(cfg, now=now)
    r["daily"] = True
    return r


class GameInfo:
    """importable_games 的行：name + 程序目录 + 探测到的主 exe（可为空）。"""

    def __init__(self, name: str, folder: str, exe: str = "") -> None:
        self.name = name
        self.folder = folder
        self.exe = exe


def importable_games(cfg: dict) -> list[GameInfo]:
    """游戏列表里能导入程序库的程序：目录存在且能探测到主 exe。

    命中 check.removed_games / excluded 的不导入（用户已明确不要它们）。
    """
    ck = cfg.get("check") or {}
    skip = set(core.get_removed_games(cfg))
    skip |= {str(x or "").strip() for x in (ck.get("excluded") or [])}
    out: list[GameInfo] = []
    seen: set[str] = set()
    for g in core.all_games(cfg):
        if g.name in seen or g.name in skip:
            continue
        seen.add(g.name)
        folder = g.folder or ""
        if not folder or not os.path.isdir(folder):
            continue
        out.append(GameInfo(name=g.name, folder=folder, exe=probe_main_exe(folder)))
    return out


# 辅助 exe：崩溃上报 / 更新器 / 安装卸载等，不是自动化主程序（v1.10.19）
_AUX_EXE_HINTS = (
    "crashpad", "crashhandler", "crashreport", "crash_reporter",
    "updater", "unins", "uninstall", "vcredist", "installer", "createdump",
)
# 已知自动化主程序名片段（优先于体积最大）
_MAIN_EXE_HINTS = ("mfaa", "m9a", "maa", "bettergi", "march7th", "onedragon")


def probe_main_exe(folder: str) -> str:
    """从自动化程序目录里猜主 exe：先排除辅助 exe（crashpad / updater 等），
    优先目录同名或已知自动化主程序名，其次体积最大的顶层 exe。

    v1.10.19 修复：MFAALangrisser 目录里 necrashpad_handler.exe（859KB）比
    MFAAvalonia.exe（277KB）大，旧逻辑按「体积最大」把启动路径选成了 crashpad
    辅助程序，启动即退出码 1。
    """
    folder = (folder or "").strip()
    if not folder or not os.path.isdir(folder):
        return ""
    try:
        fname = os.path.basename(folder.rstrip("\\/")).lower()
        same_name = ""
        best = ("", 0)
        fallback = ("", 0)     # 全是辅助 exe 时的兜底
        for n in os.listdir(folder):
            low = n.lower()
            if not low.endswith(".exe"):
                continue
            p = os.path.join(folder, n)
            if not os.path.isfile(p):
                continue
            stem = low[:-4]
            try:
                size = os.path.getsize(p)
            except OSError:
                size = 0
            if size > fallback[1]:
                fallback = (p, size)
            if any(h in stem for h in _AUX_EXE_HINTS):
                continue
            if not same_name and (stem == fname
                                  or any(h in stem for h in _MAIN_EXE_HINTS)):
                same_name = p
            if size > best[1]:
                best = (p, size)
        if same_name:
            return same_name
        return best[0] or fallback[0]
    except OSError:
        return ""


def type_of_path(path: str) -> str:
    """按扩展名猜程序类型：.py/.pyw → python，.bat/.cmd → bat，其余 exe。"""
    low = (path or "").lower()
    if low.endswith((".py", ".pyw")):
        return "python"
    if low.endswith((".bat", ".cmd")):
        return "bat"
    return "exe"


# ---------------------------------------------------------------- 自动读取启动参数（v1.10.2）

def _first_json(path: str):
    """读 JSON 文件；损坏/缺失返回 None。"""
    try:
        import json
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return None


def detect_args_for(path: str) -> str:
    """按程序路径自动读自动化程序自己的配置，猜出「启动即开工」的参数。

    覆盖（与本机自动化程序一一对应，读不到 / 不认识返回 ""）：
    - MFAAvalonia（MFAA*/m9a 等）：config/instances 里第一个实例名
      → --autostart -i "<实例名>" --quit-after-run
    - MFW-PyQt6（mab 等）：config/configs 里名字带「日常」的配置 id
      → --config-id <id> --direct-run
    - BetterGI：目录下有 BetterGI.exe → startOneDragon <第一条一条龙配置名>
    - March7th Assistant：目录下有 March7th Launcher.exe → daily -e
    - 一条龙系列（OneDragon-Launcher 等）→ -o -c
    """
    path = (path or "").strip()
    if not path:
        return ""
    # 路径指向目录 → 用探测出的主 exe；指向 exe → 用它自己
    if os.path.isdir(path):
        path = probe_main_exe(path)
        if not path:
            return ""
    folder = os.path.dirname(path) or "."
    exe = os.path.basename(path).lower()

    # 1) MFAAvalonia：exe 名含 mfaa / m9a，或有 config/instances
    if ("mfaa" in exe or "m9a" in exe
            or os.path.isdir(os.path.join(folder, "config", "instances"))):
        inst_dir = os.path.join(folder, "config", "instances")
        if os.path.isdir(inst_dir):
            for n in sorted(os.listdir(inst_dir)):
                if not n.lower().endswith(".json"):
                    continue
                d = _first_json(os.path.join(inst_dir, n))
                if isinstance(d, dict):
                    name = str(d.get("InstanceName") or "").strip()
                    if name:
                        return '--autostart -i "%s" --quit-after-run' % name
        return ""

    # 2) MFW-PyQt6：mab.exe / 有 config/configs
    if exe.startswith("mab") or os.path.isdir(os.path.join(folder, "config", "configs")):
        cfg_dir = os.path.join(folder, "config", "configs")
        if os.path.isdir(cfg_dir):
            # 优先名字带「日常」的配置
            daily_id, first_id = "", ""
            for n in sorted(os.listdir(cfg_dir)):
                if not n.lower().endswith(".json"):
                    continue
                cid = n[:-5]
                if not first_id:
                    first_id = cid
                d = _first_json(os.path.join(cfg_dir, n))
                if isinstance(d, dict) and "日常" in str(d.get("name") or ""):
                    daily_id = cid
                    break
            cid = daily_id or first_id
            if cid:
                return "--config-id %s --direct-run" % cid
        return ""

    # 3) BetterGI
    if "bettergi" in exe:
        name = ""
        od_dir = os.path.join(folder, "User", "OneDragon")
        if os.path.isdir(od_dir):
            for n in sorted(os.listdir(od_dir)):
                if n.lower().endswith(".json"):
                    name = n[:-5]
                    break
        return "startOneDragon %s" % name if name else "startOneDragon"

    # 4) March7th Assistant（日常实训 + 跑完退出）
    if "march7th" in exe:
        return "daily -e"

    # 5) 一条龙系列（绝区零 / 崩坏三旧版等 OneDragon-Launcher）
    if "onedragon" in exe.replace("-", "").replace("_", "") or "launcher" in exe:
        return "-o -c"

    return ""


# ---------------------------------------------------------------- 自动化通知（v1.10.1 / v1.10.23）

NOTIFY_TIMINGS = ("always", "done", "failed")   # 都发 / 仅成功 / 仅失败
NOTIFY_DING_SOURCES = ("daily", "custom")       # 沿用日常检查 / 单独一套钉钉配置

OLD_DEFAULT_NOTIFY_TEMPLATE = (
    "【自动化】{链名} · {状态}\n"
    "总用时 {总用时}，{日期} {时间}\n"
    "{结果详情}")

DEFAULT_NOTIFY_TEMPLATE = (
    "【{来源}】{名称} · {状态}\n"
    "开始 {开始时间} · 结束 {结束时间}（总用时 {总用时}）\n"
    "{结果详情}")

DEFAULT_STEP_NOTIFY_TEMPLATE = (
    "【{来源}】{名称}\n"
    "{步骤}：{状态} · {日期} {时间}（用时 {用时}）\n"
    "{说明}")

# v1.10.50：队列每个任务最终结果改用「队列执行已完成」模板，带已执行/所有程序进度；
# 程序日常检查命中完成时用「程序日常已完成」模板。
DEFAULT_DONE_NOTIFY_TEMPLATE = (
    "【队列执行已完成】{名称} · {状态}\n"
    "进度 {已执行}/{总数} · {日期} {时间}（用时 {用时}）\n"
    "{说明}")

DEFAULT_DAILY_DONE_NOTIFY_TEMPLATE = (
    "【程序日常已完成】{游戏}\n"
    "命中 {命中时间} · 检查 {检查时间}")

# 模板变量占位符说明（自动化设置对话框里展示）
NOTIFY_VARS = ("{来源}", "{名称}", "{链名}", "{状态}", "{开始时间}", "{结束时间}",
               "{总用时}", "{结果详情}", "{日期}", "{时间}")
NOTIFY_STEP_VARS = ("{来源}", "{名称}", "{步骤}", "{步骤名}", "{序号}", "{状态}",
                    "{用时}", "{尝试次数}", "{说明}", "{日期}", "{时间}")

_STATUS_TEXT = {
    "done": "成功", "failed": "失败", "timeout": "超时",
    "cancelled": "已停止", "stopped": "已停止", "pending": "待续跑",
    "skipped": "已跳过",
}
_STATUS_MARK = {"done": "✓", "failed": "✗", "timeout": "⏱", "pending": "·", "skipped": "·"}


def _notify_ts_text(ts: float) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except Exception:
        return "—"


def _notify_elapsed_text(sec) -> str:
    try:
        total = max(0, int(round(float(sec))))
    except (TypeError, ValueError):
        return "—"
    return "%02d:%02d" % (total // 60, total % 60)


def _notify_parse_ts(text) -> Optional[float]:
    """解析 "YYYY-MM-DD HH:MM:SS" 时间串；解析失败返回 None。"""
    try:
        return time.mktime(time.strptime(str(text or "")[:19],
                                         "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return None


def notify_cfg(cfg: dict) -> dict:
    """取/补齐 automation.notify 段；非法类型回默认（不炸 UI）。"""
    a = automation_cfg(cfg)
    n = a.get("notify")
    if not isinstance(n, dict):
        n = {}
        a["notify"] = n
    n.setdefault("enabled", False)
    # v1.10.25 整轮结束汇总通知开关；v1.10.31 单步/单任务通知开关（粒度分段）
    n.setdefault("summary_enabled", True)
    n.setdefault("step_enabled", True)
    n.setdefault("timing", "always")
    if n["timing"] not in NOTIFY_TIMINGS:
        n["timing"] = "always"
    # 未显式选择钉钉来源时：已有单独 Webhook 的沿用单独配置（兼容旧配置），
    # 否则默认沿用日常检查的钉钉配置（v1.10.23）
    if n.get("dingtalk_source") not in NOTIFY_DING_SOURCES:
        n["dingtalk_source"] = ("custom" if str(n.get("webhook") or "").strip()
                                else "daily")
    n.setdefault("webhook", "")
    n.setdefault("secret", "")
    n.setdefault("windows_toast", False)
    # v1.10.31 自动化独立通知渠道：分别设置模式下由本字段决定；统一模式下沿用日常检查
    raw_ch = n.get("channels")
    if isinstance(raw_ch, str):
        raw_ch = [raw_ch]
    if isinstance(raw_ch, list):
        n["channels"] = [c for c in raw_ch if c in ("dingtalk", "windows")]
    else:
        ch = []
        if (n["dingtalk_source"] == "custom"
                or str(n.get("webhook") or "").strip()
                or not core.notify_separate(cfg)):
            ch.append("dingtalk")
        if n["windows_toast"]:
            ch.append("windows")
        n["channels"] = ch
    tpl = n.get("template")
    if not isinstance(tpl, str) or not tpl.strip():
        n["template"] = DEFAULT_NOTIFY_TEMPLATE
    stpl = n.get("step_template")
    if not isinstance(stpl, str) or not stpl.strip():
        n["step_template"] = DEFAULT_STEP_NOTIFY_TEMPLATE
    # v1.10.50：旧配置里若已自定义「单任务结果」模板，把它迁到新的
    # 「队列执行已完成」模板（队列每个任务最终结果现在走 done_template）。
    done = n.get("done_template")
    if not isinstance(done, str) or not done.strip():
        if stpl and stpl != DEFAULT_STEP_NOTIFY_TEMPLATE:
            n["done_template"] = stpl
        else:
            n["done_template"] = DEFAULT_DONE_NOTIFY_TEMPLATE
    if not isinstance(n.get("daily_done_template"), str) or not n["daily_done_template"].strip():
        n["daily_done_template"] = DEFAULT_DAILY_DONE_NOTIFY_TEMPLATE
    return n


def notify_channels(cfg: dict, nf: Optional[dict] = None) -> List[str]:
    """自动化通知实际使用的渠道列表（v1.10.31）。

    统一模式 → 沿用日常检查的渠道；分别设置模式 → 用 automation.notify.channels。
    """
    if not core.notify_separate(cfg):
        return core.get_notify_channels(cfg)
    n = notify_cfg(cfg) if nf is None else (nf or {})
    ch = n.get("channels")
    if isinstance(ch, str):
        ch = [ch]
    if isinstance(ch, list):
        return [c for c in ch if c in ("dingtalk", "windows")]
    return (["dingtalk"] if str(n.get("dingtalk_source") or "daily") != "daily"
            else []) + (["windows"] if n.get("windows_toast") else [])


def notify_dingtalk_creds(cfg: dict, nf: Optional[dict] = None) -> Tuple[str, str, str]:
    """自动化通知实际使用的钉钉凭据 (webhook, secret, 来源)。

    统一模式 → 沿用日常检查的钉钉机器人；分别设置模式 → 用自动化的独立凭据，
    支持自动化与日常检查各用一个钉钉机器人。
    """
    n = notify_cfg(cfg) if nf is None else (nf or {})
    if not core.notify_separate(cfg):
        d = cfg.get("dingtalk") if isinstance(cfg, dict) else None
        d = d if isinstance(d, dict) else {}
        return (str(d.get("webhook") or "").strip(),
                str(d.get("secret") or "").strip(), "daily")
    webhook = str(n.get("webhook") or "").strip()
    secret = str(n.get("secret") or "").strip()
    # 分别设置模式下未填独立 Webhook 且来源为 daily 时，沿用日常检查的钉钉凭据
    if webhook or str(n.get("dingtalk_source") or "") != "daily":
        return (webhook, secret, "custom")
    d = cfg.get("dingtalk") if isinstance(cfg, dict) else None
    d = d if isinstance(d, dict) else {}
    return (str(d.get("webhook") or "").strip(),
            str(d.get("secret") or "").strip(), "daily")


def notify_timing_allows(nf: dict, status: str) -> bool:
    """通知时机过滤：always 全发 / done 仅成功 / failed 仅失败与停止。"""
    timing = str((nf or {}).get("timing") or "always")
    if timing == "done":
        return status == "done"
    if timing == "failed":
        return status != "done"
    return True


def _queue_result_lines(entries: list) -> List[str]:
    """队列汇总明细：按实际开始执行时间排序（未执行的排最后）。"""
    ordered = []
    for i, e in enumerate(entries or []):
        if not isinstance(e, dict):
            continue
        status = str(e.get("status") or "pending")
        detail = str(e.get("detail") or "").strip()
        executed = (status in ("done", "failed", "timeout")
                    and not detail.startswith("未执行"))
        if not executed:
            ordered.append(((1, 0.0, i), e))
            continue
        ts = 1e18
        txt = str(e.get("started_at") or "").strip()
        if txt:
            try:
                ts = time.mktime(time.strptime(txt[:19], "%Y-%m-%d %H:%M:%S"))
            except Exception:
                pass
        ordered.append(((0, ts, i), e))
    ordered.sort(key=lambda pair: pair[0])

    lines = []
    for _key, e in ordered:
        status = str(e.get("status") or "pending")
        name = str(e.get("name") or "未命名任务")
        detail = str(e.get("detail") or "").strip()
        if status not in ("done", "failed", "timeout") or detail.startswith("未执行"):
            row = "· %s" % name
            if detail:
                row += "：" + detail
            lines.append(row)
            continue
        mark = _STATUS_MARK.get(status, "✓" if status == "done" else "✗")
        row = "%s %s" % (mark, name)
        if e.get("elapsed_sec") is not None:
            row += "（%s）" % _notify_elapsed_text(e.get("elapsed_sec"))
        attempts = int(e.get("attempt") or 0)
        if attempts > 1:
            row += " · 尝试 %d 次" % attempts
        if status != "done" and detail:
            clean = re.sub(r"用时\s*\d+:\d+", "", detail).strip(" ：;，")
            if clean:
                row += "：" + clean
        lines.append(row)
    return lines


def set_notify_template_value(cfg: dict, field: str, text: str, default: str) -> None:
    """写入 automation.notify 下的单条模板；空串或与默认相同时回退默认。"""
    n = notify_cfg(cfg)
    text = (text or "").strip()
    if text and text != default:
        n[field] = text
    else:
        n.pop(field, None)


def _notify_clean_detail(detail) -> str:
    """去掉通知说明里的冗余「用时 X:Y」，只保留业务描述。"""
    return re.sub(r"用时\s*\d+:\d+", "", str(detail or "")).strip(" ：;，")


def _queue_progress(entries: list) -> tuple[int, int, int, int]:
    """返回 (已执行, 总数, 成功, 失败/超时)。未执行与跳过不算已执行。"""
    entries = entries or []
    total = len(entries)
    done = sum(1 for e in entries if str(e.get("status") or "") == "done")
    bad = sum(1 for e in entries if str(e.get("status") or "") in ("failed", "timeout"))
    return done + bad, total, done, bad


def render_summary_notify_text(cfg: dict, source: str, name: str, status: str,
                               started_ts: float, ended_ts: float,
                               result_lines: list, empty_text: str = "无步骤记录",
                               progress: Optional[tuple] = None) -> str:
    """渲染整轮汇总通知。progress=(已执行, 总数, 成功, 失败/超时)。"""
    n = notify_cfg(cfg)
    try:
        ended = float(ended_ts)
    except (TypeError, ValueError):
        ended = time.time()
    try:
        started = float(started_ts)
    except (TypeError, ValueError):
        started = ended
    elapsed = max(0, int(round(ended - started)))
    detail = "\n".join(str(x) for x in (result_lines or []) if str(x).strip()) or empty_text
    prog = tuple(progress or ())
    executed = int(prog[0]) if len(prog) > 0 else 0
    total = int(prog[1]) if len(prog) > 1 else 0
    ok_n = int(prog[2]) if len(prog) > 2 else 0
    bad_n = int(prog[3]) if len(prog) > 3 else 0
    vals = {
        "来源": source or "自动化",
        "名称": name or "未命名",
        "链名": name or "未命名",
        "队列名": name or "未命名",
        "状态": _STATUS_TEXT.get(status, "失败"),
        "开始时间": _notify_ts_text(started),
        "结束时间": _notify_ts_text(ended),
        "总用时": _notify_elapsed_text(elapsed),
        "结果详情": detail,
        "日期": time.strftime("%Y-%m-%d", time.localtime(ended)),
        "时间": time.strftime("%H:%M:%S", time.localtime(ended)),
        "已执行": executed,
        "总数": total,
        "进度": "%d/%d" % (executed, total),
        "成功": ok_n,
        "失败": bad_n,
    }
    text = n.get("template") or DEFAULT_NOTIFY_TEMPLATE
    for k, v in vals.items():
        text = text.replace("{" + k + "}", str(v))
    return text


def render_step_notify_text(cfg: dict, source: str, name: str, step_label: str,
                            step_name: str, status: str, elapsed_sec=None,
                            detail: str = "", when: Optional[float] = None,
                            index: int = 0, attempt=None) -> str:
    """渲染单任务完成通知（队列每个任务最终结果）。"""
    n = notify_cfg(cfg)
    try:
        ts = float(when) if when is not None else time.time()
    except (TypeError, ValueError):
        ts = time.time()
    raw_detail = str(detail or "").strip()
    clean = re.sub(r"用时\s*\d+:\d+", "", raw_detail).strip(" ：;，")
    vals = {
        "来源": source or "自动化",
        "名称": name or "未命名",
        "链名": name or "未命名",
        "队列名": name or "未命名",
        "步骤": step_label or step_name or "步骤",
        "步骤名": step_name or step_label or "步骤",
        "序号": str(int(index or 0)),
        "状态": _STATUS_TEXT.get(status, "失败"),
        "用时": (_notify_elapsed_text(elapsed_sec) if elapsed_sec is not None else "—"),
        "尝试次数": ("第 %d 次" % int(attempt)) if attempt else "—",
        "说明": clean,
        "日期": time.strftime("%Y-%m-%d", time.localtime(ts)),
        "时间": time.strftime("%H:%M:%S", time.localtime(ts)),
    }
    text = n.get("step_template") or DEFAULT_STEP_NOTIFY_TEMPLATE
    for k, v in vals.items():
        text = text.replace("{" + k + "}", str(v))
    return text.rstrip()


def render_queue_notify_text(cfg: dict, name: str, status: str,
                             started_ts: float, ended_ts: float,
                             entries: list) -> str:
    """渲染队列执行汇总通知（自动带已执行/所有程序进度）。"""
    return render_summary_notify_text(cfg, "队列执行", name or "队列执行",
                                      status, started_ts, ended_ts,
                                      _queue_result_lines(entries), "无任务记录",
                                      progress=_queue_progress(entries))


def render_queue_done_notify_text(cfg: dict, entry: dict, executed: int,
                                  total: int, index: int = 0) -> str:
    """渲染队列单个任务最终结果通知（「队列执行已完成」模板，v1.10.50）。"""
    n = notify_cfg(cfg)
    status = str((entry or {}).get("status") or "")
    try:
        ts = _notify_parse_ts((entry or {}).get("ended_at")) or time.time()
    except Exception:
        ts = time.time()
    vals = {
        "来源": "队列执行",
        "名称": str((entry or {}).get("name") or "未命名任务"),
        "状态": _STATUS_TEXT.get(status, "失败"),
        "已执行": max(0, int(executed or 0)),
        "总数": max(0, int(total or 0)),
        "进度": "%d/%d" % (max(0, int(executed or 0)), max(0, int(total or 0))),
        "序号": max(0, int(index or 0)),
        "用时": _notify_elapsed_text((entry or {}).get("elapsed_sec")),
        "尝试次数": ("第 %d 次" % int((entry or {}).get("attempt") or 0))
        if (entry or {}).get("attempt") else "—",
        "说明": _notify_clean_detail((entry or {}).get("detail")),
        "日期": time.strftime("%Y-%m-%d", time.localtime(ts)),
        "时间": time.strftime("%H:%M:%S", time.localtime(ts)),
    }
    text = n.get("done_template") or DEFAULT_DONE_NOTIFY_TEMPLATE
    for k, v in vals.items():
        text = text.replace("{" + k + "}", str(v))
    return text.rstrip()


def render_program_daily_notify_text(cfg: dict, info: dict) -> str:
    """渲染「程序日常已完成」通知（v1.10.50，仅日志检查命中完成时发送）。"""
    n = notify_cfg(cfg)
    info = info or {}
    hit_ts = float(info.get("match_ts") or 0) or time.time()
    checked_ts = float(info.get("checked_ts") or time.time()) or time.time()
    vals = {
        "游戏": str(info.get("game") or "未知游戏"),
        "任务": str(info.get("task") or ""),
        "命中时间": _notify_ts_text(hit_ts),
        "检查时间": _notify_ts_text(checked_ts),
        "详情": str(info.get("detail") or ""),
    }
    text = n.get("daily_done_template") or DEFAULT_DAILY_DONE_NOTIFY_TEMPLATE
    for k, v in vals.items():
        text = text.replace("{" + k + "}", str(v))
    return text.rstrip()


def migrate_notify_v11031(cfg: dict) -> bool:
    """v1.10.31：把旧 windows_toast / dingtalk_source 同步成独立通知渠道。"""
    n = automation_cfg(cfg).get("notify")
    if not isinstance(n, dict):
        return False
    changed = False
    old = n.get("channels")
    ch = [c for c in old if c in ("dingtalk", "windows")] if isinstance(old, list) else None
    if ch is None:
        ch = []
        src = str(n.get("dingtalk_source") or "daily")
        is_sep = core.notify_separate(cfg)
        if (is_sep and src == "custom") or (src == "custom" and str(n.get("webhook") or "").strip()):
            ch.append("dingtalk")
        if n.get("windows_toast"):
            ch.append("windows")
        n["channels"] = ch
        changed = True
    elif bool(n.get("windows_toast")) != ("windows" in ch):
        n["windows_toast"] = "windows" in ch
        changed = True
    return changed


def migrate_notify_v11023(cfg: dict) -> bool:
    """v1.10.23 自动化通知升级：每步通知 + 队列通知 + 独立/沿用钉钉配置。

    - 尚未配置过 automation.notify：按新默认开启（钉钉默认沿用日常检查配置、
      系统通知仅汇总）；
    - 已有配置：补齐 step_template / dingtalk_source；旧默认汇总模板升级为含
      起止时间的新默认；其余用户自定义值保持不动。返回是否改动。
    """
    a = automation_cfg(cfg)
    n = a.get("notify")
    if not isinstance(n, dict) or not n:
        a["notify"] = {
            "enabled": True, "timing": "always", "dingtalk_source": "daily",
            "webhook": "", "secret": "", "windows_toast": True,
            "summary_enabled": True,
            "template": DEFAULT_NOTIFY_TEMPLATE,
            "step_template": DEFAULT_STEP_NOTIFY_TEMPLATE,
        }
        return True
    changed = False
    # v1.10.25：已有配置补「整轮结束汇总通知」开关（默认开启，保持旧行为）
    if not isinstance(n.get("summary_enabled"), bool):
        n["summary_enabled"] = True
        changed = True
    if n.get("dingtalk_source") not in NOTIFY_DING_SOURCES:
        n["dingtalk_source"] = ("custom" if str(n.get("webhook") or "").strip()
                                else "daily")
        changed = True
    if not isinstance(n.get("step_template"), str) or not n["step_template"].strip():
        n["step_template"] = DEFAULT_STEP_NOTIFY_TEMPLATE
        changed = True
    tpl = str(n.get("template") or "").strip()
    if not tpl or tpl == OLD_DEFAULT_NOTIFY_TEMPLATE:
        if n.get("template") != DEFAULT_NOTIFY_TEMPLATE:
            n["template"] = DEFAULT_NOTIFY_TEMPLATE
            changed = True
    return changed


# ---------------------------------------------------------------- 日志

class _ChainLogger:
    """每一步都写文件：append + flush，中断后日志不会丢。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sink = None          # GUI 回调（工作线程里调用）

    def set_sink(self, fn) -> None:
        self._sink = fn

    def log_dir(self) -> str:
        return os.path.join(core.cache_dir(), "automation_logs")

    def today_file(self) -> str:
        return os.path.join(self.log_dir(), "auto-%s.log" % time.strftime("%Y-%m-%d"))

    def write(self, msg: str, level: str = "INFO") -> str:
        line = "[%s] [%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), level, msg)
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
            if not n.startswith("auto-") or not n.endswith(".log"):
                continue
            p = os.path.join(self.log_dir(), n)
            try:
                if (time.time() - os.path.getmtime(p)) > keep_days * 86400:
                    os.remove(p)
                    removed += 1
            except OSError:
                pass
        return removed


log = _ChainLogger()


def split_args(text: str) -> list[str]:
    """拆分 Windows 命令行参数：保留路径反斜杠，只剥掉成对包裹的引号。

    shlex.split(posix=False) 会把 '"C:\\dir with space"' 的引号原样留在参数里，
    subprocess.list2cmdline 再拼命令行时被转义成内嵌引号，子进程拿到的 argv
    会多一对引号。这里逐项去掉首尾成对的 ' / "；引号不闭合时退化为空白切分。
    """
    if not text or not text.strip():
        return []
    try:
        parts = shlex.split(text, posix=False)
    except ValueError:
        parts = text.split()
    out = []
    for p in parts:
        if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"'):
            p = p[1:-1]
        out.append(p)
    return out


def build_program_cmd(entry) -> list[str]:
    """按程序库条目（dict）构造启动命令。"""
    def _g(key, default=""):
        return entry.get(key, default) if isinstance(entry, dict) else getattr(entry, key, default)

    path = os.path.expandvars(os.path.expanduser(str(_g("path", "") or "").strip()))
    if not path:
        raise ValueError("未填写程序路径")
    args = split_args(_g("args", "") or "")
    t = str(_g("type", "exe") or "exe").strip()
    if t == "python":
        interp = (str(_g("interpreter", "") or "").strip()
                  or shutil.which("python") or shutil.which("py"))
        if not interp:
            raise ValueError("找不到 python.exe：请在条目里填「解释器路径」")
        return [interp, path] + args
    if t == "bat":
        return ["cmd.exe", "/c", path] + args
    # .lnk 快捷方式先解析出目标程序：直接 Popen .lnk 会报 WinError 193
    if str(path).lower().endswith(".lnk"):
        target = shortcut.resolve_shortcut(path)
        if not target:
            raise ValueError(f"无法解析快捷方式（目标不存在或文件损坏）：{path}")
        path = target
    return [path] + args


def launch_program(prog: dict) -> tuple[bool, str, int]:
    """从程序库单独启动一个程序，返回 (ok, 说明, pid)。"""
    t = str(prog.get("type") or "exe")
    if t == "wait":
        return False, "等待步骤无需启动程序", 0
    try:
        cmd = build_program_cmd(prog)
    except Exception as e:
        return False, str(e), 0
    raw = os.path.expandvars(os.path.expanduser(str(prog.get("path") or "")))
    wd = os.path.dirname(shortcut.resolve_shortcut(raw) or raw)
    if not os.path.isdir(wd):
        wd = None
    try:
        proc = subprocess.Popen(cmd, cwd=wd, creationflags=CREATE_NO_WINDOW,
                                env=_child_env())
    except Exception as e:
        return False, str(e), 0
    log.write("程序库手动启动「%s」：%s（PID=%d）"
              % (prog.get("name") or "?", subprocess.list2cmdline(cmd), proc.pid))
    return True, "已启动「%s」" % (prog.get("name") or "?"), proc.pid


_RUN_LINE_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s+\[(\w+)\]\s+"
    r"步骤\s+\d+/\d+「([^」]+)」(开始|完成|失败|已取消)")


def last_run_by_program() -> dict:
    """从最近运行日志解析每个程序/步骤的最后一次运行记录。

    返回 {步骤名: {"time": "MM-DD HH:MM", "status", "detail"}}；
    按日期升序读、逐行覆盖，因此留下的就是最近一次状态。
    """
    d = log.log_dir()
    try:
        names = sorted(n for n in os.listdir(d)
                       if re.fullmatch(r"auto-\d{4}-\d{2}-\d{2}\.log", n or ""))
    except OSError:
        return {}
    out: dict = {}
    for n in names:
        try:
            with open(os.path.join(d, n), "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = _RUN_LINE_RE.match(line)
                    if not m:
                        continue
                    ts, _lvl, step, action = m.groups()
                    status = {"开始": ("running", "运行中"),
                              "完成": ("done", "完成"),
                              "失败": ("failed", "失败"),
                              "已取消": ("cancelled", "已取消")}[action]
                    out[step] = {"time": ts[5:16], "status": status[0], "detail": status[1]}
        except OSError:
            continue
    return out


# ---------------------------------------------------------------- 进程 / 窗口


def wegame_login_window_visible() -> bool:
    """WeGame 登录窗口是否可见（v1.10.50）。

    判定口径：存在可见顶层窗口且标题包含 wegame，并且窗口所属进程是
    wegame.exe。登录成功后该窗口会隐藏；持续 20 秒未消失视为需要重新登录。
    """
    if os.name != "nt":
        return False
    cands = windows_by_title("wegame")
    if not cands:
        return False
    pids = {int(pid) for _hwnd, pid, _title in cands if pid}
    if not pids:
        return False
    try:
        for pid, _ppid, exe in process_table():
            if int(pid) in pids and str(exe or "").lower() == "wegame.exe":
                return True
    except Exception:
        return False
    return False


def windows_by_title(keyword: str) -> list[tuple[int, int, str]]:
    """返回 (hwnd, pid, title) 列表：可见窗口标题包含关键词（不分大小写）。"""
    kw = (keyword or "").strip().lower()
    if not kw:
        return []
    user32 = ctypes.windll.user32
    out: list[tuple[int, int, str]] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return 1
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return 1
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value or ""
            if kw in title.lower():
                pid = ctypes.c_uint()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                out.append((hwnd, pid.value, title))
        except Exception:
            pass
        return 1

    try:
        user32.EnumWindows(WNDENUMPROC(_cb), 0)
    except Exception:
        pass
    return out


def process_table() -> list[tuple[int, int, str]]:
    """系统进程快照：[(pid, ppid, exe_lower)]；取不到返回 []。"""
    out: list[tuple[int, int, str]] = []
    try:
        TH32CS_SNAPPROCESS = 0x2

        class PEB32(ctypes.Structure):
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
            pe = PEB32()
            pe.dwSize = ctypes.sizeof(PEB32)
            ok = k32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(pe))
            while ok:
                out.append((int(pe.th32ProcessID), int(pe.th32ParentProcessID),
                            (pe.szExeFile or "").lower()))
                ok = k32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(pe))
        finally:
            k32.CloseHandle(ctypes.c_void_p(snap))
    except Exception:
        pass
    return out


def _running_names(names: list[str]) -> set[str]:
    """在系统进程里找目标名（小写匹配，含 .exe 后缀也按后缀比较）。"""
    found: set[str] = set()
    want_list = [str(n).lower() for n in names if str(n).strip()]
    if not want_list:
        return found
    for _pid, _ppid, exe in process_table():
        for want in want_list:
            if exe == want or exe == want + ".exe":
                found.add(want)
    return found


def _norm_win_path(p: str) -> str:
    """Windows 路径归一化（小写、统一分隔符），用于比较进程映像路径。"""
    try:
        return os.path.normcase(os.path.normpath(
            os.path.expandvars(os.path.expanduser(str(p or "").strip()))))
    except Exception:
        return str(p or "").strip().lower()


def _proc_image_path(pid: int) -> str:
    """按 PID 取完整可执行文件路径（取不到返回空串）。"""
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.QueryFullProcessImageNameW.restype = ctypes.c_int
        k32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)]
        h = k32.OpenProcess(0x1000, 0, int(pid))       # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(1024)
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return buf.value or ""
        finally:
            k32.CloseHandle(h)
    except Exception:
        pass
    return ""


def _pids_by_exe_path(target_path: str, exclude=None) -> set[int]:
    """找出映像路径等于 target_path 的进程 PID（已排除 exclude 与本进程树）。"""
    want = _norm_win_path(target_path)
    if not want:
        return set()
    base = os.path.basename(want)
    ex = set(exclude or ())
    out: set[int] = set()
    for pid, _ppid, exe in process_table():
        if not exe or (exe != base and exe != base + ".exe" and exe + ".exe" != base):
            continue
        if pid in ex:
            continue
        img = _proc_image_path(pid)
        if img and _norm_win_path(img) == want:
            out.add(pid)
    return out


def _child_env() -> dict:
    """给子进程一个干净的启动环境。

    冻结后的本程序会把 PyInstaller / PySide6 的内部变量与打包目录路径
    塞进自己的环境（_PYI_* / QT_PLUGIN_PATH / PATH 里的 _internal 等），
    直接继承会让外部 Python 脚本加载到本程序自带的 Qt / Python 运行库，
    或加载外层的注入 shim（sitecustomize）导致子进程启动异常。
    """
    env = dict(os.environ)
    for k in ("_PYI_ARCHIVE_FILE", "_PYI_PARENT_PROCESS_LEVEL", "_MEIPASS2",
              "PYSIDE6_OPTION_PYTHON_ENUM"):
        env.pop(k, None)
    try:
        app_root = os.path.normcase(os.path.abspath(core.app_dir()))
    except Exception:
        app_root = ""
    # 去掉只属于本程序打包运行时的 Qt/Python 变量
    for k in ("QT_PLUGIN_PATH", "QML2_IMPORT_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"):
        v = env.get(k)
        if v and app_root and os.path.normcase(os.path.abspath(v)).startswith(app_root):
            env.pop(k, None)
    pp = env.get("PYTHONPATH")
    if pp:
        parts = pp.split(os.pathsep)
        kept = [p for p in parts if p and "sandbox-center-runtime-kit" not in p.lower()
                and (not app_root or not os.path.normcase(os.path.abspath(p)).startswith(app_root))]
        if len(kept) != len([p for p in parts if p]):
            if kept:
                env["PYTHONPATH"] = os.pathsep.join(kept)
            else:
                env.pop("PYTHONPATH", None)
    path = env.get("PATH")
    if path:
        kept = []
        for seg in path.split(os.pathsep):
            s = seg.strip()
            if not s:
                continue
            low = s.lower()
            if "sandbox-center-runtime-kit" in low:
                continue
            try:
                if app_root and os.path.normcase(os.path.abspath(s)).startswith(app_root):
                    continue
            except Exception:
                pass
            kept.append(s)
        env["PATH"] = os.pathsep.join(kept)
    return env


def _safe_pids(pids, table: list[tuple[int, int, str]]) -> list[int]:
    """剔除本进程及其祖先进程，避免清理脚本/游戏进程时误杀引擎自身。"""
    parents = {pid: ppid for pid, ppid, _exe in table}
    protect: set[int] = set()
    cur = os.getpid()
    for _ in range(16):
        if not cur or cur in protect or cur <= 0:
            break
        protect.add(cur)
        cur = parents.get(cur, 0)
    return [int(p) for p in pids if p and int(p) not in protect]


def _descendant_pids(root: int, table: list[tuple[int, int, str]]) -> set[int]:
    """root 自身 + 全部后代 pid（父进程已退出时子进程仍保留原 ppid，同样能命中）。"""
    out = {int(root)}
    changed = True
    while changed:
        changed = False
        for pid, ppid, _exe in table:
            if pid not in out and ppid in out:
                out.add(pid)
                changed = True
    return out


def kill_by_names(names) -> list[str]:
    """按进程名强制结束（taskkill /F /T /IM），绝不结束本进程及其祖先进程。

    返回实际命中并结束的进程名（未在运行的不计入）。"""
    raw = split_names(names)
    if not raw:
        return []
    table = process_table()
    killed: list[str] = []
    for name in raw:
        nm = os.path.basename(name).lower()
        exe = nm if nm.endswith(".exe") else nm + ".exe"
        hit = [pid for pid, _ppid, e in table
               if (e == nm or e == exe) and pid != os.getpid()]
        hit = _safe_pids(hit, table)
        if not hit:
            continue
        did = False
        for pid in hit:
            try:
                r = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                                   creationflags=CREATE_NO_WINDOW,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=15)
                if r.returncode == 0:
                    did = True
            except Exception:
                pass
        if did:
            killed.append(exe)
    return killed


def kill_tree(pid: int) -> None:
    if not pid or pid <= 0 or int(pid) == os.getpid():
        return
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                       creationflags=CREATE_NO_WINDOW,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=15)
    except Exception:
        pass


def close_windows_by_title(keyword: str) -> int:
    n = 0
    for _hwnd, pid, _title in windows_by_title(keyword):
        kill_tree(pid)
        n += 1
    return n


# ==================== 结束判定 / M9A 多开号关闭（v1.10.19） ====================

def migrate_finish_v11019(cfg: dict) -> int:
    """旧 finish=exit / pid → script_closed。

    v1.10.19 删除脚本链的「程序退出（返回码 0）」结束判定（只看结束方式，
    与不看返回码的 script_closed 重复且会误判秒退）；旧数据的 exit/pid 迁移为
    script_closed。返回迁移的步骤数。
    """
    a = cfg.get("automation")
    if not isinstance(a, dict):
        return 0
    n = 0
    for ch in (a.get("chains") or []):
        if not isinstance(ch, dict):
            continue
        for st in (ch.get("steps") or []):
            if isinstance(st, dict) and st.get("finish") in ("exit", "pid"):
                st["finish"] = "script_closed"
                n += 1
    return n


def m9a_instance_config(path: str, args: str = "") -> Optional[dict]:
    """读 M9A / MFAAvalonia 程序目录的实例配置（config/instances/*.json）。

    按启动参数里的实例名（-i / --instance）匹配 InstanceName；没给或匹配不上
    时取第一个实例。非 M9A 目录 / 读不到返回 None。
    """
    folder = os.path.dirname(str(path or "").strip())
    inst_dir = os.path.join(folder, "config", "instances")
    if not inst_dir or not os.path.isdir(inst_dir):
        return None
    inst_name = ""
    arg_s = str(args or "")
    m = re.search(r'(?:^|\s)(?:-i|--instance)\s+"([^"]+)"', arg_s)
    if m:
        inst_name = m.group(1).strip()
    else:
        m = re.search(r'(?:^|\s)(?:-i|--instance)\s+(\S+)', arg_s)
        if m:
            inst_name = m.group(1).strip()
    files = sorted(n for n in os.listdir(inst_dir)
                   if n.lower().endswith(".json") and ".bak" not in n.lower())
    first = None
    for n in files:
        try:
            d = json.load(open(os.path.join(inst_dir, n), encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        if first is None:
            first = d
        if inst_name and str(d.get("InstanceName") or "").strip() == inst_name:
            return d
    return first


def _mumu_index_of_instance(inst):
    """从 M9A 实例配置里取 MuMu 多开号（vmindex，0=设备1）；读不到返回 None。

    v1.10.24：以「实际连接目标」为准。MFA 运行时按当前选中的 ADB 设备启动/连接，
    EmulatorMultiInstanceNumber 常是历史遗留默认值（如 0），以前按它优先导致
    关错设备（剑与远征/众神派对实际用 2 号竖屏设备却去关了 0/1 号，1999 实际用
    0 号却关了 1 号），残留模拟器不退出。依次取：
      1. AdbDevice.Config → {"extras": {"mumu": {"index": N, "path": ...}}}（当前选中设备）；
      2. EmulatorConfig 里的 `-v N`（如 " -p pkg -v 1"）；
      3. AdbDevice.AdbSerial 端口推断：MuMu 端口 = 16384 + 32 × vmindex；
      4. EmulatorMultiInstanceNumber（旧字段兜底）。
    """
    if not isinstance(inst, dict):
        return None
    ad = inst.get("AdbDevice")
    if isinstance(ad, dict):
        cfg_raw = ad.get("Config")
        try:
            c = json.loads(cfg_raw) if isinstance(cfg_raw, str) else (cfg_raw or {})
            idx = ((c.get("extras") or {}).get("mumu") or {}).get("index")
            if idx is not None and str(idx).strip() != "":
                return int(idx)
        except Exception:
            pass
    ec = str(inst.get("EmulatorConfig") or "")
    m = re.search(r"(?:^|\s)-v\s+(\d+)", ec)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            pass
    if isinstance(ad, dict):
        serial = str(ad.get("AdbSerial") or inst.get("AdbSerial") or "").strip()
        m2 = re.search(r":(\d+)$", serial)
        if m2:
            try:
                port = int(m2.group(1))
            except ValueError:
                port = -1
            if port >= 16384 and (port - 16384) % 32 == 0:
                return (port - 16384) // 32
    raw = inst.get("EmulatorMultiInstanceNumber")
    if raw is not None and str(raw).strip() != "":
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    return None


def _mumu_manager_of_instance(inst) -> str:
    """从 M9A 实例配置里定位与所选设备配套的 MuMuManager.exe；找不到返回 ""。

    v1.10.24：与多开号同源——先按 AdbDevice 当前选中设备定位（Config 里的
    mumu.path → AdbDevice.AdbPath 同目录），再退回顶层 AdbPath / SoftwarePath。
    以前顶层 AdbPath 优先：1999（M9A）顶层指向 v5 的 adb，实际连的是 v4
    （D:/Game/YXReverse1999-12.0），关停时误用 v5 管理器去关 v5 的设备。
    同一安装根下兼容 v5 的 `nx_main/MuMuManager.exe` 与 v4 的 `shell/MuMuManager.exe`。
    """
    if not isinstance(inst, dict):
        return ""
    cands = []
    ad = inst.get("AdbDevice")
    if isinstance(ad, dict):
        cfg_raw = ad.get("Config")
        try:
            c = json.loads(cfg_raw) if isinstance(cfg_raw, str) else (cfg_raw or {})
            mp = ((c.get("extras") or {}).get("mumu") or {}).get("path")
            if mp:
                root = str(mp)
                cands.append(os.path.join(root, "nx_main", "MuMuManager.exe"))
                cands.append(os.path.join(root, "shell", "MuMuManager.exe"))
                cands.append(os.path.join(root, "MuMuManager.exe"))
        except Exception:
            pass
        adb_dev = str(ad.get("AdbPath") or "").strip()
        if adb_dev:
            cands.append(os.path.join(os.path.dirname(adb_dev), "MuMuManager.exe"))
    adb = str(inst.get("AdbPath") or "").strip()
    if adb:
        cands.append(os.path.join(os.path.dirname(adb), "MuMuManager.exe"))
    sw = str(inst.get("SoftwarePath") or "").strip()
    if sw:
        d = os.path.dirname(sw)
        cands.append(os.path.join(d, "MuMuManager.exe"))
        cands.append(os.path.join(d, "shell", "MuMuManager.exe"))
        cands.append(os.path.join(d, "nx_main", "MuMuManager.exe"))
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return ""


def find_mumu_manager() -> str:
    """定位本机 MuMuManager.exe（v1.10.20 读不到程序级配置时的兜底）。

    注册表卸载项（InstallLocation / DisplayIcon）→ 常见安装目录；找不到返回 ""。
    """
    dirs = []
    try:
        import winreg
        for root, base in ((winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
                           (winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall")):
            try:
                k = winreg.OpenKey(root, base)
            except OSError:
                continue
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(k, i)
                    i += 1
                except OSError:
                    break
                if "mumu" not in sub.lower():
                    continue
                try:
                    sk = winreg.OpenKey(k, sub)
                except OSError:
                    continue
                for val in ("InstallLocation", "DisplayIcon"):
                    try:
                        v, _t = winreg.QueryValueEx(sk, val)
                    except OSError:
                        continue
                    sval = str(v or "").strip().strip('"')
                    if sval:
                        dirs.append(sval if os.path.isdir(sval)
                                    else os.path.dirname(sval))
    except Exception:
        pass
    dirs += [r"D://ProgramFiles//MuMuPlayer", r"C://Program Files//Netease//MuMuPlayer-12.0"]
    for d in dirs:
        for sub in ("", "nx_main", "shell", os.path.join("shell", "nx_main")):
            c = os.path.join(d, sub, "MuMuManager.exe") if sub else os.path.join(d, "MuMuManager.exe")
            if os.path.isfile(c):
                return c
    return ""


def mumu_target_for_program(path: str, args: str = ""):
    """按 M9A 实例配置定位该程序使用的 MuMu 设备：(MuMuManager.exe, 多开号) | None。

    多开号（v1.10.20）：EmulatorMultiInstanceNumber → AdbDevice.Config extras.mumu.index
    → EmulatorConfig `-v N`；管理器路径：AdbPath 同目录 → AdbDevice.Config 的 mumu.path
    → SoftwarePath 同目录。读不到返回 None。
    """
    inst = m9a_instance_config(path, args)
    if not inst:
        return None
    idx = _mumu_index_of_instance(inst)
    if idx is None:
        return None
    mgr = _mumu_manager_of_instance(inst)
    if not mgr:
        return None
    return (mgr, idx)


def mumu_device_index(path: str, args: str = "", default: int = 0) -> int:
    """该程序使用的 MuMu 多开号（vmindex）；读不到按默认设备（default=0 → 设备1）。"""
    inst = m9a_instance_config(path, args)
    idx = _mumu_index_of_instance(inst) if inst else None
    return int(default) if idx is None else int(idx)


def mumu_close_target(path: str, args: str = "", default_index: int = 0):
    """关闭模拟器设备用的 (MuMuManager.exe, 多开号)（v1.10.20）。

    M9A 配置能读到 → 用实际多开号与管理器；读不到多开号 → 按默认设备
    （default_index=0，设备1），管理器从程序配置或注册表兜底找；都没有 → None。
    """
    t = mumu_target_for_program(path, args)
    if t:
        return t
    inst = m9a_instance_config(path, args)
    idx = _mumu_index_of_instance(inst) if inst else None
    if idx is None:
        idx = int(default_index)
    mgr = (_mumu_manager_of_instance(inst) if inst else "") or find_mumu_manager()
    if not mgr:
        return None
    return (mgr, idx)


def mumu_device_state(manager: str, index: int):
    """查询指定 MuMu 多开号运行状态：返回 info JSON dict；失败返回 None。"""
    try:
        r = subprocess.run([manager, "info", "--vmindex", str(index)],
                           creationflags=CREATE_NO_WINDOW,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=8)
        if r.returncode != 0:
            return None
        d = json.loads((r.stdout or b"").decode("utf-8", "replace"))
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def shutdown_mumu_device(manager: str, index: int, timeout: float = 20.0) -> bool:
    """关掉指定多开号的 MuMu 设备并核验确实停止（v1.10.21）。

    MuMuManager control --vmindex <index> shutdown → info --vmindex <index>
    轮询 is_process_started / is_android_started；未停稳则重试一次。
    """
    ok = False
    for attempt in range(2):
        try:
            r = subprocess.run([manager, "control", "--vmindex", str(index), "shutdown"],
                               creationflags=CREATE_NO_WINDOW,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=timeout)
            ok = (r.returncode == 0)
        except Exception:
            ok = False
        deadline = time.time() + (float(timeout) if attempt == 0 else 6.0)
        while time.time() < deadline:
            st = mumu_device_state(manager, index)
            if st is None:
                if ok:
                    return True
                break
            if not st.get("is_process_started") and not st.get("is_android_started"):
                return True
            time.sleep(0.5)
        if attempt == 0:
            time.sleep(0.5)
    return False


# ==================== MuMu 关闭兜底（v1.10.53） ====================

def _tcp_port_open(port: int, timeout: float = 0.25) -> bool:
    import socket
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _listen_pids_on_port(port: int) -> list:
    """解析 `netstat -ano -p tcp`：本机 port 上处于 LISTENING 的 PID 列表。"""
    out = []
    try:
        r = subprocess.run(["netstat", "-ano", "-p", "tcp"],
                           creationflags=CREATE_NO_WINDOW,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=8)
        if r.returncode != 0 or not r.stdout:
            return out
        try:
            txt = r.stdout.decode("gbk", "replace")
        except Exception:
            txt = r.stdout.decode("utf-8", "replace")
        want = str(int(port))
        for ln in txt.splitlines():
            parts = ln.split()
            if len(parts) < 5 or parts[0].upper() != "TCP":
                continue
            if parts[1].rsplit(":", 1)[-1] != want:
                continue
            # 中文/英文系统状态列均输出 LISTENING；再兜底看外部地址端口是否为 0
            if not (parts[3].upper() == "LISTENING" or parts[2].endswith(":0")):
                continue
            try:
                pid = int(parts[4])
            except ValueError:
                continue
            if pid > 0 and pid not in out:
                out.append(pid)
    except Exception:
        pass
    return out


def force_close_mumu_device(index: int, manager: str = "", timeout: float = 6.0):
    """MuMu 设备优雅关闭失败后的兜底：结束该设备 adb 端口对应的模拟器进程。

    只杀「监听 16384+32×index 且进程名属于模拟器」的 PID——多开共用同名进程
    （MuMuNxDevice.exe）时不会连坐其它设备。返回 (ok, detail)。
    """
    try:
        idx = int(index)
    except (TypeError, ValueError):
        return False, "多开号无效"
    port = 16384 + 32 * idx
    pids = _listen_pids_on_port(port)
    if not pids:
        return False, "未找到监听 adb 端口 %d 的设备进程" % port
    table = {}
    try:
        for p, _pp, exe in process_table():
            table[int(p)] = str(exe or "")
    except Exception:
        table = {}
    killed = []
    skipped = []
    for pid in pids:
        exe = table.get(pid, "")
        if exe and not is_emulator_process(exe):
            skipped.append("%d(%s)" % (pid, exe))
            continue
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           creationflags=CREATE_NO_WINDOW,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=10)
            killed.append(pid)
        except Exception:
            pass
    if not killed:
        return False, ("端口 %d 的进程不是模拟器进程，未结束：%s" % (port, "、".join(skipped))
                       if skipped else "结束设备进程失败（端口 %d）" % port)
    deadline = time.time() + max(0.5, float(timeout))
    while time.time() < deadline:
        if not _tcp_port_open(port):
            break
        time.sleep(0.25)
    still_open = _tcp_port_open(port)
    msg = "已结束 PID %s（adb 端口 %d）" % ("、".join(str(p) for p in killed), port)
    if still_open:
        msg += "，但端口仍被占用"
    return (not still_open), msg
