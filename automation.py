# -*- coding: utf-8 -*-
"""自动化脚本链引擎（移植自 OneDragon ScriptChainer 的脚本链能力）。

把「依次启动多个自动化程序、盯完一个再开下一个」的链式执行追加到日常检查器：
- 链配置存在 config.json 的 "automation" 段（随主配置一起原子保存）；
- **每一步**都写运行日志：cache_dir()/automation_logs/auto-YYYYMMDD.log，
  逐行追加、即写即刷，中断后日志不会丢；
- 断点状态持久化在 cache_dir()/automation_state.json，每次状态翻转都原子落盘；
  程序重启 / 中途退出后可从「第一个未完成步」继续（done 的步自动跳过）；
- 进程收尾参考 ScriptChainer 的 ProcessManager：taskkill /T /F 兜底清理
  （完成后可选按窗口标题清理残留）。

本模块不依赖 PySide6，可直接命令行运行：
    python automation.py --chain 链名 [--resume]
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import List, Optional

import chain_relay
import core

CREATE_NO_WINDOW = 0x08000000
LOG_KEEP_DAYS = 30           # 运行日志保留天数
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


def timeout_desc(minutes: float) -> str:
    """超时上限的人性化文案：整分钟显示分钟，其余显示秒/分秒。"""
    try:
        sec = int(round(max(0.0, float(minutes or 0)) * 60))
    except (TypeError, ValueError):
        sec = 0
    if sec <= 0:
        return "不限时"
    if sec % 60 == 0:
        return "%d 分钟" % (sec // 60)
    if sec < 60:
        return "%d 秒" % sec
    return "%d 分 %d 秒" % (sec // 60, sec % 60)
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
TYPE_CHOICES = ("exe", "python", "bat", "wait")
TYPE_DESC = {"exe": "程序/快捷方式", "python": "Python 脚本", "bat": "批处理",
             "wait": "等待时间"}

# wait 步骤的 args 形态：<分钟数>（如 "30" = 等 30 分钟）或 "HH:MM"（等到每天该时刻，
# 已过则等明天的该时刻）
WAIT_MINUTES_RE = re.compile(r"^\d{1,4}(?:\.\d{1,2})?$")
WAIT_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def wait_step_desc(step: "ScriptStep") -> str:
    """wait 步骤的展示文案。"""
    raw = (step.args or "").strip()
    if WAIT_CLOCK_RE.match(raw):
        suffix = "（过点即执行）" if getattr(step, "wait_past", "tomorrow") == "immediate" else ""
        return "等到每天 %s%s" % (raw, suffix)
    try:
        m = float(raw)
        if m > 0:
            return "等待 %g 分钟" % m
    except ValueError:
        pass
    return "等待（未设置时长/时刻）"


def wait_step_deadline(step: "ScriptStep", now: float | None = None) -> float:
    """wait 步骤的目标时间戳：相对时长 = now + 分钟；HH:MM = 今天该时刻。

    wait_past="immediate"：已过该时刻立即完成（参考 ScriptChainer 时间闸门语义）；
    wait_past="tomorrow"（默认）：已过则等明天同一时刻。
    """
    raw = (step.args or "").strip()
    now = time.time() if now is None else now
    m = WAIT_CLOCK_RE.match(raw)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            lt = time.localtime(now)
            target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0,
                                  0, 0, -1))
            if target <= now:
                if getattr(step, "wait_past", "tomorrow") == "immediate":
                    return now
                target += 86400
            return target
    try:
        return now + max(0.0, float(raw)) * 60
    except ValueError:
        return now

# ---------------------------------------------------------------- 步骤 / 链模型


@dataclass
class ScriptStep:
    """链中的一步。字段尽量与 ScriptChainer 的脚本配置对齐（子集）。"""

    name: str = ""
    type: str = "exe"            # exe | python | bat
    path: str = ""
    args: str = ""
    workdir: str = ""            # 空 = 取程序所在目录
    interpreter: str = ""        # python 类型用；空则 PATH 里的 python.exe
    finish: str = "script_closed"  # script_closed | game_closed | game_or_script_closed | window | log | fixed
    window_keyword: str = ""     # window 判定：窗口标题关键词
    process_name: str = ""       # exit 判定的补充：按进程名跟踪（快捷方式启动时用）
    game_process_name: str = ""  # 游戏进程名（逗号分隔），游戏关闭判定 / 完成后关闭游戏
    script_process_name: str = ""  # 脚本进程名（逗号分隔，留空跟踪启动的程序本身）
    kill_script_after_done: bool = False  # 判定完成后关闭脚本进程（参考 ScriptChainer）
    kill_game_after_done: bool = False    # 判定完成后关闭游戏进程（参考 ScriptChainer）
    log_file: str = ""           # log 判定：外部日志文件路径（空则盯本步 stdout）
    log_marker: str = ""         # log 判定：完成标记字符串
    fixed_minutes: float = 10.0  # fixed 判定：固定等待分钟数
    timeout_minutes: float = 0.0  # 0 = 不限时；到点强制结束本步并继续下一步
    retry_count: int = 0          # 失败后重试次数（0 = 不重试；超时不重试）
    retry_delay_seconds: int = 5  # 每次重试前等待秒数
    wait_past: str = "tomorrow"  # wait=HH:MM 已过时刻：tomorrow | immediate
    use_cmd: bool = False        # exe 步骤：经 cmd.exe /d /s /c 启动（只改启动方式）
    enabled: bool = True
    stop_on_fail: bool = True    # 失败时中断整条链
    close_windows: bool = False  # 完成后按窗口标题/进程树清理残留
    # 完成后追加启动的程序（v1.10.0）：不等待、不判定、不影响链状态；
    # 与 close_windows 清理互不冲突（清理先跑，再启动）。
    post_type: str = "none"      # none | exe | python | bat
    post_path: str = ""
    post_args: str = ""
    post_name: str = ""          # 程序库里的名称（仅展示用）

    @staticmethod
    def from_dict(d: dict) -> "ScriptStep":
        d = d or {}
        st = ScriptStep()
        for f in ("name", "type", "path", "args", "workdir", "interpreter",
                  "finish", "window_keyword", "process_name",
                  "game_process_name", "script_process_name",
                  "log_file", "log_marker", "post_path", "post_args", "post_name"):
            v = d.get(f)
            if isinstance(v, str):
                setattr(st, f, v.strip())
        if isinstance(d.get("script_process_name"), (list, tuple)):
            st.script_process_name = ",".join(split_names(d.get("script_process_name")))
        if isinstance(d.get("game_process_name"), (list, tuple)):
            st.game_process_name = ",".join(split_names(d.get("game_process_name")))
        for f in ("fixed_minutes", "timeout_minutes"):
            try:
                setattr(st, f, float(d.get(f) or 0))
            except (TypeError, ValueError):
                setattr(st, f, 10.0 if f == "fixed_minutes" else 0.0)
        for f, default in (("retry_count", 0), ("retry_delay_seconds", 5)):
            raw = d.get(f)
            try:
                setattr(st, f, int(default if raw is None else raw))
            except (TypeError, ValueError):
                setattr(st, f, default)
        st.retry_count = max(0, min(20, int(st.retry_count)))
        st.retry_delay_seconds = max(0, min(3600, int(st.retry_delay_seconds)))
        st.wait_past = str(d.get("wait_past") or "tomorrow").strip()
        if st.wait_past not in chain_relay.PAST_CHOICES:
            st.wait_past = "tomorrow"
        st.enabled = bool(d.get("enabled", True))
        st.stop_on_fail = bool(d.get("stop_on_fail", True))
        st.close_windows = bool(d.get("close_windows", False))
        st.kill_script_after_done = bool(d.get("kill_script_after_done", False))
        st.kill_game_after_done = bool(d.get("kill_game_after_done", False))
        st.use_cmd = bool(d.get("use_cmd", False))
        st.post_type = str(d.get("post_type") or "none").strip() or "none"
        if st.post_type not in ("none", "exe", "python", "bat"):
            st.post_type = "none"
        if st.type not in TYPE_CHOICES:
            st.type = "exe"
        if st.finish == "pid":
            st.finish = "script_closed"
        if st.finish not in FINISH_CHOICES:
            st.finish = "script_closed"
        return st

    def is_wait(self) -> bool:
        """等待时间步骤（v1.10.3）：不启动任何程序，只等到点。"""
        return self.type == "wait"

    def to_dict(self) -> dict:
        return {
            "name": self.name, "type": self.type, "path": self.path,
            "args": self.args, "workdir": self.workdir,
            "interpreter": self.interpreter, "finish": self.finish,
            "window_keyword": self.window_keyword,
            "process_name": self.process_name,
            "game_process_name": self.game_process_name,
            "script_process_name": self.script_process_name,
            "kill_script_after_done": self.kill_script_after_done,
            "kill_game_after_done": self.kill_game_after_done,
            "log_file": self.log_file,
            "log_marker": self.log_marker, "fixed_minutes": self.fixed_minutes,
            "timeout_minutes": self.timeout_minutes,
            "retry_count": self.retry_count,
            "retry_delay_seconds": self.retry_delay_seconds,
            "wait_past": self.wait_past,
            "use_cmd": self.use_cmd,
            "enabled": self.enabled,
            "stop_on_fail": self.stop_on_fail, "close_windows": self.close_windows,
            "post_type": self.post_type, "post_path": self.post_path,
            "post_args": self.post_args, "post_name": self.post_name,
        }

    def finish_desc(self) -> str:
        if self.is_wait():
            return wait_step_desc(self)
        if self.finish == "window":
            return f"窗口「{self.window_keyword or '?'}」关闭"
        if self.finish == "log":
            src = os.path.basename(self.log_file) if self.log_file else "输出"
            return f"{src} 出现「{self.log_marker or '?'}」"
        if self.finish == "fixed":
            return f"等待 {self.fixed_minutes:g} 分钟"
        if self.finish == "script_closed":
            names = split_names(self.script_process_name)
            if names:
                return "脚本退出（%s）" % "、".join(names)
            return "脚本进程退出"
        if self.finish == "game_closed":
            names = split_names(self.game_process_name)
            return "游戏退出（%s）" % ("、".join(names) if names else "未填进程名")
        if self.finish == "game_or_script_closed":
            names = split_names(self.game_process_name)
            tail = "游戏退出（%s）或脚本退出" % ("、".join(names) if names else "未填进程名")
            return tail
        return "进程退出"


def automation_cfg(cfg: dict) -> dict:
    """取/补齐主配置里的 automation 段（缺省键就地补齐，浅合并安全）。"""
    a = cfg.get("automation")
    if not isinstance(a, dict):
        a = {}
        cfg["automation"] = a
    a.setdefault("chains", [])
    a.setdefault("action_done", "none")       # none | shutdown | sleep
    a.setdefault("shutdown_delay", 60)
    a.setdefault("schedule_enabled", False)
    a.setdefault("schedule_time", "02:00")
    a.setdefault("step_delay_seconds", STEP_DELAY_DEFAULT)
    chain_relay.relay_cfg(a)
    return a


def step_delay_seconds(cfg: dict) -> float:
    """每步结束后的等待秒数（0 = 不等待；非法值回退默认）。"""
    a = cfg.get("automation") if isinstance(cfg, dict) else None
    raw = a.get("step_delay_seconds", STEP_DELAY_DEFAULT) if isinstance(a, dict) else STEP_DELAY_DEFAULT
    try:
        v = float(raw or 0)
    except (TypeError, ValueError):
        v = float(STEP_DELAY_DEFAULT)
    return max(0.0, min(float(STEP_DELAY_MAX), v))


def get_chain(cfg: dict, name: str) -> dict | None:
    for c in automation_cfg(cfg).get("chains", []):
        if isinstance(c, dict) and c.get("name") == name:
            return c
    return None


# ---------------------------------------------------------------- 程序库（v1.10.0）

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
            "game_process": str(d.get("game_process") or "").strip()}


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
                   game_process: str = "") -> bool:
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
                             "game_process": game_process}))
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
    """从脚本链推断各程序的游戏进程名（v1.10.13）。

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
    """从脚本链推断各程序的每日刷新时刻（v1.10.12）。

    规则：先以 core.DAILY_REFRESH_TIMES（联网核实的常见二游官方日常刷新时间）
    为默认表；链里「等到每天 HH:MM」等待步骤之后的程序步骤只补充表外程序，
    避免脚本链里的等待时刻覆盖官方刷新点；步骤名含「周期」或「更新」的除外，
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
    return (str(n.get("webhook") or "").strip(),
            str(n.get("secret") or "").strip(), "custom")


def notify_timing_allows(nf: dict, status: str) -> bool:
    """通知时机过滤：always 全发 / done 仅成功 / failed 仅失败与停止。"""
    timing = str((nf or {}).get("timing") or "always")
    if timing == "done":
        return status == "done"
    if timing == "failed":
        return status != "done"
    return True


def _chain_result_lines(results: list) -> List[str]:
    lines = []
    for r in (results or []):
        if not isinstance(r, dict):
            continue
        ok = bool(r.get("ok"))
        status = str(r.get("status") or ("done" if ok else "failed"))
        mark = _STATUS_MARK.get(status, "✓" if ok else "✗")
        name = str(r.get("name") or "步骤 %d" % (int(r.get("index") or 0) + 1))
        detail = str(r.get("detail") or "")
        elapsed = r.get("elapsed")
        # detail 形如「用时 02:03」或「返回码 2（非 0 视为失败）」：用时单独摘出来
        m = re.search(r"用时\s*(\d+):(\d+)", detail)
        if m:
            if elapsed is None:
                elapsed = int(m.group(1)) * 60 + int(m.group(2))
            detail = re.sub(r"用时\s*\d+:\d+", "", detail).strip(" ：:")
        row = "%s %s" % (mark, name)
        if elapsed is not None:
            row += "（%s）" % _notify_elapsed_text(elapsed)
        if not ok and detail:
            row += "：" + detail
        lines.append(row)
    return lines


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


def render_summary_notify_text(cfg: dict, source: str, name: str, status: str,
                               started_ts: float, ended_ts: float,
                               result_lines: list, empty_text: str = "无步骤记录") -> str:
    """渲染整轮汇总通知（脚本链 / 队列共用一套模板与变量）。"""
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
    }
    text = n.get("template") or DEFAULT_NOTIFY_TEMPLATE
    for k, v in vals.items():
        text = text.replace("{" + k + "}", str(v))
    return text


def render_step_notify_text(cfg: dict, source: str, name: str, step_label: str,
                            step_name: str, status: str, elapsed_sec=None,
                            detail: str = "", when: Optional[float] = None,
                            index: int = 0, attempt=None) -> str:
    """渲染单步完成通知（脚本链每一步 / 队列每个任务最终结果）。"""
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


def render_notify_text(cfg: dict, chain_name: str, status: str,
                       elapsed_sec: float, results: list,
                       started_ts: Optional[float] = None,
                       ended_ts: Optional[float] = None) -> str:
    """渲染脚本链汇总通知（兼容 v1.10.1 调用签名）。

    results 为 ChainRunner.run() 的 results（[{index, name, ok, detail}...]，
    detail 里可能带「用时 MM:SS」）。未知占位符原样保留。
    """
    try:
        ended = float(ended_ts) if ended_ts is not None else time.time()
    except (TypeError, ValueError):
        ended = time.time()
    try:
        el = float(elapsed_sec or 0)
    except (TypeError, ValueError):
        el = 0.0
    try:
        started = float(started_ts) if started_ts is not None else ended - el
    except (TypeError, ValueError):
        started = ended - el
    return render_summary_notify_text(cfg, "脚本链", chain_name or "未命名链",
                                      status, started, ended,
                                      _chain_result_lines(results))


def render_queue_notify_text(cfg: dict, name: str, status: str,
                             started_ts: float, ended_ts: float,
                             entries: list) -> str:
    """渲染队列执行汇总通知。"""
    return render_summary_notify_text(cfg, "队列执行", name or "队列执行",
                                      status, started_ts, ended_ts,
                                      _queue_result_lines(entries), "无任务记录")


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


def build_program_cmd(entry) -> list[str]:
    """按程序库条目（dict）/ 脚本链步骤（ScriptStep）构造启动命令，两处共用。"""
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
    return [path] + args


def launch_program(prog: dict) -> tuple[bool, str, int]:
    """从程序库单独启动一个程序（不经过脚本链），返回 (ok, 说明, pid)。"""
    t = str(prog.get("type") or "exe")
    if t == "wait":
        return False, "等待步骤无需启动程序", 0
    try:
        cmd = build_program_cmd(prog)
    except Exception as e:
        return False, str(e), 0
    wd = os.path.dirname(os.path.expandvars(os.path.expanduser(str(prog.get("path") or ""))))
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


# ---------------------------------------------------------------- 断点状态


def state_path() -> str:
    return os.path.join(core.cache_dir(), "automation_state.json")


def load_state() -> dict:
    try:
        with open(state_path(), "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_state(st: dict) -> None:
    """原子写：临时文件 + os.replace，写一半崩溃也不会留下截断 JSON。"""
    st["updated_at"] = time.time()
    p = state_path()
    tmp = p + ".tmp"
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
    except OSError:
        pass


def clear_state() -> None:
    try:
        os.remove(state_path())
    except OSError:
        pass


def clear_state_for(name: str) -> None:
    """删除链时清掉它的断点记录（保留定时触发标记，避免当天重复触发）。"""
    st = load_state()
    if st.get("chain") != name:
        return
    keep = {}
    if st.get("last_schedule_fire"):
        keep["last_schedule_fire"] = st["last_schedule_fire"]
    if keep:
        save_state(keep)
    else:
        clear_state()


def update_state_chain(old: str, new: str) -> None:
    """重命名链时同步断点记录里的链名（否则旧断点失联，下次运行无法续跑）。"""
    st = load_state()
    if old and new and st.get("chain") == old:
        st["chain"] = new
        save_state(st)


def split_args(text: str) -> list[str]:
    """拆分 Windows 命令行参数：保留路径反斜杠，只剥掉成对包裹的引号。

    shlex.split(posix=False) 会把 '"C:\\\\dir with space"' 的引号原样留在参数里，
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


def resume_index(st: dict, total: int) -> int:
    """第一个未完成步的索引；全部完成返回 total。

    已成功（done）、超时强制结束并继续（timeout）、已跳过（skipped）都算已处理，
    续跑时不再重跑。"""
    ss = st.get("step_states")
    if not isinstance(ss, list):
        return 0
    finished = ("done", "timeout", "skipped")
    for i, s in enumerate(ss[:max(0, total)]):
        if not isinstance(s, dict) or s.get("status") not in finished:
            return i
    return max(0, total)


def pending_resume() -> tuple[str, int]:
    """返回 (链名, 恢复索引)；无可恢复的断点返回 ("", -1)。"""
    st = load_state()
    if not st.get("chain"):
        return ("", -1)
    idx = resume_index(st, len(st.get("step_states") or []))
    if idx < len(st.get("step_states") or []):
        return (str(st.get("chain")), idx)
    return ("", -1)


# ---------------------------------------------------------------- 进程 / 窗口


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
    for hwnd, pid, _title in windows_by_title(keyword):
        kill_tree(pid)
        n += 1
    return n


# ---------------------------------------------------------------- 运行器


class ChainRunner:
    """跑一条链。在调用者的线程里同步执行（GUI 侧放到 QThread）。"""

    def __init__(self, chain: dict, cancel: threading.Event, emit=None,
                 resume: bool = False, step_delay: float = 0.0,
                 start_index: int | None = None) -> None:
        self.chain = chain or {}
        self.cancel = cancel
        self._emit = emit or (lambda ev: None)
        self.resume = bool(resume)
        self.start_index = start_index
        try:
            self.step_delay = max(0.0, min(float(STEP_DELAY_MAX), float(step_delay or 0)))
        except (TypeError, ValueError):
            self.step_delay = 0.0

    def _event(self, **ev) -> None:
        try:
            self._emit(ev)
        except Exception:
            pass

    # ---- 对外 ----
    def run(self) -> dict:
        name = self.chain.get("name") or "未命名链"
        steps = [ScriptStep.from_dict(d) for d in self.chain.get("steps", [])]
        t0 = time.time()
        log.cleanup()
        prev = load_state()
        prev_states = prev.get("step_states") if isinstance(prev.get("step_states"), list) else []
        start_idx = 0
        manual_start = False
        if self.start_index is not None and len(steps) > 0:
            try:
                si = int(self.start_index)
            except (TypeError, ValueError):
                si = 0
            start_idx = max(0, min(len(steps) - 1, si))
            manual_start = start_idx > 0
        # 显式「从本步开始」优先，其次才是「从断点继续」；「运行」一律从头开始
        if (not manual_start and self.resume and prev.get("chain") == name
                and prev_states):
            idx = resume_index(prev, len(steps))
            if 0 < idx < len(steps):
                start_idx = idx
        st: dict = {}
        # 定时触发标记不随链状态重置丢失，否则 60 秒后的下一次 tick 会再次触发
        if prev.get("last_schedule_fire"):
            st["last_schedule_fire"] = prev["last_schedule_fire"]
        st["chain"] = name
        st["run_id"] = time.strftime("%Y%m%d-%H%M%S")
        # 续跑时只沿用断点之前的已完成/跳过状态；断点及之后的步骤一律 pending
        st["step_states"] = []
        for i in range(len(steps)):
            if manual_start and i < start_idx:
                st["step_states"].append({"status": "skipped",
                                           "detail": "从第 %d 步开始" % (start_idx + 1)})
            elif (not manual_start and i < start_idx
                  and i < len(prev_states) and isinstance(prev_states[i], dict)):
                old = prev_states[i]
                st["step_states"].append({"status": old.get("status") or "done",
                                           "detail": old.get("detail") or ""})
            else:
                st["step_states"].append({"status": "pending", "detail": ""})
        if manual_start:
            log.write("===== 开始运行：链「%s」共 %d 步（从第 %d 步开始）====="
                      % (name, len(steps), start_idx + 1))
        elif start_idx > 0:
            log.write("===== 恢复运行：链「%s」共 %d 步，从第 %d 步继续 ====="
                      % (name, len(steps), start_idx + 1))
        else:
            log.write("===== 开始运行：链「%s」共 %d 步 =====" % (name, len(steps)))
        save_state(st)
        self._event(kind="chain", status="running", name=name)
        if manual_start:
            detail = "从第 %d 步开始" % (start_idx + 1)
            for j in range(start_idx):
                self._event(kind="step", index=j, status="skipped", detail=detail)

        # 链级「启动前操作」（v1.10.6）：等待到指定时刻后再执行第一步
        pa = chain_relay.pre_action(self.chain)
        if pa["type"] == "wait_clock" and pa["clock"] and manual_start:
            log.write("链「%s」从第 %d 步开始，跳过启动前等待（%s）"
                      % (name, start_idx + 1, chain_relay.pre_action_desc(self.chain)))
        elif pa["type"] == "wait_clock" and pa["clock"]:
            pre_step = ScriptStep(name="启动前等待", type="wait", args=pa["clock"],
                                  wait_past=pa["past"])
            deadline = wait_step_deadline(pre_step)
            desc = pre_step.finish_desc()
            log.write("链「%s」%s：%s" % (name, chain_relay.pre_action_desc(self.chain), desc))
            self._event(kind="pre_action", status="waiting", detail=desc)
            while True:
                if self.cancel.wait(1.0):
                    log.write("链「%s」启动前等待被取消" % name, "WARN")
                    self._event(kind="chain", status="cancelled", name=name)
                    return {"chain": name, "status": "cancelled",
                            "elapsed": int(time.time() - t0), "results": [],
                            "log_file": log.today_file(), "resumed_from": 1,
                            "post_action": chain_relay.post_action(self.chain)}
                if time.time() >= deadline:
                    log.write("链「%s」启动前等待已到点，开始执行" % name)
                    self._event(kind="pre_action", status="done", detail="已到点")
                    break

        results = []
        failed = False
        cancelled = False
        for i in range(start_idx, len(steps)):
            step = steps[i]
            if self.cancel.is_set():
                cancelled = True
                log.write("第 %d/%d 步前收到停止请求，链中断（可从断点继续）"
                          % (i + 1, len(steps)), "WARN")
                break
            if not step.enabled:
                st["step_states"][i] = {"status": "skipped", "detail": "已停用"}
                save_state(st)
                log.write("步骤 %d/%d「%s」已停用，跳过" % (i + 1, len(steps), step.name or step.path))
                self._event(kind="step", index=i, status="skipped", detail="已停用",
                            name=step.name or step.path)
                continue
            step_name = (step.name or ("等待" if step.is_wait()
                                       else os.path.basename(step.path))
                         or ("步骤 %d" % (i + 1)))
            ss = st["step_states"][i]
            ss["status"] = "running"
            ss["detail"] = ""
            save_state(st)
            self._event(kind="step", index=i, status="running", detail="",
                        name=step_name)
            step_t0 = time.time()
            log.write("步骤 %d/%d「%s」开始：%s"
                      % (i + 1, len(steps), step_name,
                         wait_step_desc(step) if step.is_wait() else self._cmd_desc(step)))
            tries = max(0, int(step.retry_count or 0))
            attempt = 0
            while True:
                ok, detail, timed_out = self._run_step(step, i, len(steps))
                if ok or self.cancel.is_set() or attempt >= tries:
                    break
                attempt += 1
                log.write("步骤 %d/%d「%s」失败：%s，%d 秒后重试（第 %d/%d 次）"
                          % (i + 1, len(steps), step.name, detail,
                             int(step.retry_delay_seconds), attempt, tries), "WARN")
                if self.cancel.wait(max(0.0, float(step.retry_delay_seconds or 0))):
                    break
            if self.cancel.is_set() and not ok:
                # 被主动停止：该步不记失败，保留为待续跑位置（下次从这里继续）
                cancelled = True
                ss["status"] = "pending"
                ss["detail"] = "已取消"
                save_state(st)
                self._event(kind="step", index=i, status="pending", detail="已取消",
                            name=step_name, elapsed=int(time.time() - step_t0))
                results.append({"index": i, "name": step.name, "ok": False,
                                "detail": detail, "status": "pending"})
                log.write("步骤 %d/%d「%s」已取消，链中断（可从断点继续）"
                          % (i + 1, len(steps), step.name), "WARN")
                break
            step_status = ("timeout" if timed_out else "done") if ok else "failed"
            ss["status"] = step_status
            ss["detail"] = detail
            save_state(st)
            self._event(kind="step", index=i, status=step_status, detail=detail,
                        name=step_name, elapsed=int(time.time() - step_t0),
                        attempts=attempt + 1)
            results.append({"index": i, "name": step.name, "ok": ok,
                            "detail": detail, "status": step_status})
            if ok:
                log.write("步骤 %d/%d「%s」完成：%s" % (i + 1, len(steps), step.name, detail))
                self._launch_post(step, "步骤 %d/%d" % (i + 1, len(steps)))
            else:
                failed = True
                log.write("步骤 %d/%d「%s」失败：%s" % (i + 1, len(steps), step.name, detail),
                          "ERROR")
                if step.stop_on_fail:
                    log.write("按步骤设置，失败后中断整条链（可从断点继续）", "WARN")
                    break
            # 步骤间隔（参考 ScriptChainer：每步结束后 10 秒再开下一步）
            if self.step_delay > 0 and i < len(steps) - 1:
                remain = max(0, len(steps) - 1 - i)
                log.write("等待 %g 秒后开始下一步（剩余 %d 步）" % (self.step_delay, remain))
                if self.cancel.wait(self.step_delay):
                    cancelled = True
                    log.write("步骤间隔期间收到停止请求，链中断（可从断点继续）", "WARN")
                    break

        status = "cancelled" if cancelled else ("failed" if failed else "done")
        elapsed = int(time.time() - t0)
        if not cancelled:
            log.write("===== 链「%s」%s，用时 %02d:%02d ====="
                      % (name, "完成" if not failed else "有步骤失败",
                         elapsed // 60, elapsed % 60))
            self._post_action()
        self._event(kind="chain", status=status, name=name)
        return {"chain": name, "status": status, "elapsed": elapsed,
                "results": results, "log_file": log.today_file(),
                "resumed_from": start_idx + 1,
                "post_action": chain_relay.post_action(self.chain)}

    # ---- 内部 ----
    def _cmd_desc(self, step: ScriptStep) -> str:
        """完整启动命令行（含解释器 / 脚本路径 / 参数 / cmd 包装），日志与界面提示用。"""
        try:
            target = self._popen_arg(step)
            if isinstance(target, str):
                return target
            return subprocess.list2cmdline(target)
        except Exception as e:
            return "%s（参数错误：%s）" % (step.path, e)

    def _popen_arg(self, step: ScriptStep):
        """Popen 的启动目标：普通步骤是参数列表；经 cmd.exe 启动时是 cmd 命令行。"""
        cmd = self._build_cmd(step)
        if step.use_cmd and step.type == "exe":
            return 'cmd.exe /d /s /c "%s"' % subprocess.list2cmdline(cmd)
        return cmd

    def _build_cmd(self, step: ScriptStep) -> list[str]:
        return build_program_cmd(step)

    def _workdir(self, step: ScriptStep) -> str:
        wd = os.path.expandvars(os.path.expanduser(step.workdir.strip()))
        if wd and os.path.isdir(wd):
            return wd
        p = os.path.expandvars(os.path.expanduser(step.path.strip()))
        d = os.path.dirname(p)
        return d if os.path.isdir(d) else ""

    def _launch_post(self, step: ScriptStep, label: str) -> None:
        """步骤完成后的追加程序（v1.10.0）：Popen 即走，不等也不判定。

        失败只写日志，不影响本步/整条链的成功状态。"""
        if step.post_type == "none" or not step.post_path.strip():
            return
        try:
            fake = ScriptStep(name=step.post_name or "完成后程序",
                              type=step.post_type if step.post_type != "none" else "exe",
                              path=step.post_path, args=step.post_args)
            cmd = self._build_cmd(fake)
            wd = self._workdir(fake)
            proc = subprocess.Popen(cmd, cwd=wd or None,
                                    creationflags=CREATE_NO_WINDOW,
                                    env=_child_env())
            log.write("%s 完成后程序「%s」已启动 PID=%d"
                      % (label, step.post_name or os.path.basename(step.post_path),
                         proc.pid))
        except Exception as e:
            log.write("%s 完成后程序启动失败：%s" % (label, e), "ERROR")

    def _track_names(self, step: ScriptStep) -> list[str]:
        return [n.strip().lower() for n in (step.process_name or "").split(",") if n.strip()]

    def _game_names(self, step: ScriptStep) -> list[str]:
        return [n.lower() for n in split_names(step.game_process_name)]

    def _script_names(self, step: ScriptStep) -> list[str]:
        return [n.lower() for n in split_names(step.script_process_name)]

    def _target_base(self, step: ScriptStep) -> str:
        """exe 步骤的目标映像名（小写）；快捷方式 / 批处理返回空。"""
        if step.type != "exe":
            return ""
        p = step.path.strip()
        if not p or p.lower().endswith(".lnk"):
            return ""
        return os.path.basename(os.path.normpath(p)).lower()

    def _script_alive(self, step: ScriptStep, proc, script_names: list[str]) -> bool:
        """脚本是否仍在运行。

        - 启动的进程本身还活着；
        - 启动的进程已退出，但后代进程（父 PID 仍指向它）里有脚本进程 / 目标映像；
        - 目标 exe 仍有同路径进程在跑（排除启动前已存在的同名进程与本进程树）。
        """
        if proc is not None and proc.poll() is None:
            return True
        base = self._target_base(step)
        want = set(script_names or [])
        if base:
            want.add(base)
            if not base.endswith(".exe"):
                want.add(base + ".exe")
        table = process_table()
        if proc is not None:
            desc = _descendant_pids(proc.pid, table) - {proc.pid}
            safe = set(_safe_pids(desc, table))
            for pid, _ppid, exe in table:
                if pid in safe and (exe in want or (base and exe == base)):
                    return True
            if base:
                baseline = set(getattr(self, "_baseline_pids", set()) or set())
                hits = _pids_by_exe_path(step.path, exclude=baseline)
                if hits:
                    return True
            return False
        # 快捷方式启动（proc is None）：按进程名跟踪
        return bool(_running_names(list(want))) if want else False

    def _kill_script(self, step: ScriptStep, proc) -> list[str]:
        """关闭脚本进程：启动的进程树、残留后代进程与同路径目标进程。"""
        s_names = self._script_names(step)
        base = self._target_base(step)
        want = {w if w.endswith(".exe") else w + ".exe" for w in (s_names + ([base] if base else []))}
        killed: list[str] = []
        table = process_table()
        if proc is not None:
            if proc.poll() is None:
                kill_tree(proc.pid)
                killed.append("PID %d" % proc.pid)
            desc = _descendant_pids(proc.pid, table) - {proc.pid}
            hit = {pid for pid, _pp, exe in table
                   if pid in desc and exe in want}
            safe = _safe_pids(sorted(hit), table)
            for pid in safe:
                kill_tree(pid)
            if safe:
                killed.append(step.script_process_name or base or "脚本子进程")
            if base:
                baseline = set(getattr(self, "_baseline_pids", set()) or set())
                hits = _pids_by_exe_path(step.path, exclude=baseline)
                for pid in _safe_pids(sorted(hits), table):
                    if pid == (proc.pid if proc is not None else 0):
                        continue
                    kill_tree(pid)
                    killed.append(base)
        elif s_names or base:
            names = list(s_names) + ([base] if base else [])
            killed.extend(kill_by_names(names))
        return killed

    def _kill_game(self, step: ScriptStep) -> list[str]:
        g = self._game_names(step)
        return kill_by_names(g) if g else []

    def _proc_lifetime(self, proc, fallback: float) -> float:
        """启动进程从创建到退出的实际存活秒数（句柄可取进程时间；取不到用观察时长兜底）。"""
        try:
            from ctypes import wintypes as wt
            k32 = ctypes.windll.kernel32
            k32.GetProcessTimes.argtypes = [wt.HANDLE] + [ctypes.POINTER(wt.FILETIME)] * 4
            k32.GetProcessTimes.restype = ctypes.c_int
            c, e, k, u = wt.FILETIME(), wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
            if k32.GetProcessTimes(int(proc._handle), ctypes.byref(c), ctypes.byref(e),
                                   ctypes.byref(k), ctypes.byref(u)):
                def ft(t):
                    return (t.dwHighDateTime << 32) | t.dwLowDateTime
                sec = (ft(e) - ft(c)) / 1e7
                if 0 <= sec < 86400:
                    return sec
        except Exception:
            pass
        return fallback

    def _script_exit_result(self, proc, proc_rc, lifetime: float,
                            seen_script: bool) -> tuple[str, str]:
        """启动进程已退出时脚本类判定的统一结论。

        返回 ("fail", 文案) / ("done", 文案) / ("", "")。
        - 实际存活不足 STARTUP_FAIL_SECONDS 且返回码非 0 → 启动失败
          （如参数错误、缺 DLL、被拦截秒退，不再误判成「跑完退出」）；
        - 返回码 0 → 完成；
        - 运行过一段时间后退出（不论返回码，参照 ScriptChainer 不看返回码）→ 完成。
        """
        if proc is None:
            if seen_script:
                return "done", "脚本进程已退出，判定完成"
            return "", ""
        if proc_rc is None:
            return "", ""
        if proc_rc != 0 and lifetime < STARTUP_FAIL_SECONDS:
            return "fail", "启动后立即退出（返回码 %s）" % proc_rc
        if proc_rc != 0:
            return "done", "脚本进程已退出（返回码 %s），判定完成" % proc_rc
        return "done", "脚本进程已退出，判定完成"

    def _run_step(self, step: ScriptStep, idx: int, total: int) -> tuple[bool, str, bool]:
        """执行一步。返回 (可继续, 说明, 是否超时强制结束)。"""
        label = "步骤 %d/%d「%s」" % (idx + 1, total, step.name or os.path.basename(step.path))
        t0 = time.time()
        timeout = max(0.0, step.timeout_minutes) * 60
        cancel_waited = False

        # 等待时间步骤（v1.10.3）：不启动任何程序，到点即完成（支持停止/超时）
        if step.is_wait():
            deadline = wait_step_deadline(step, now=t0)
            if deadline <= t0:
                if (WAIT_CLOCK_RE.match((step.args or "").strip())
                        and step.wait_past == "immediate"):
                    log.write("%s 已过 %s，按「过点即执行」立即完成"
                              % (label, (step.args or "").strip()))
                else:
                    log.write("%s 等待时长/时刻未设置，立即完成" % label, "WARN")
                return True, "用时 00:00", False
            desc = wait_step_desc(step)
            lt = time.localtime(deadline)
            log.write("%s %s，到点 %s"
                      % (label, desc, time.strftime("%H:%M", lt)))
            while True:
                if self.cancel.wait(1.0):
                    return False, "已取消（断点已保存，可继续）", False
                now = time.time()
                if now >= deadline:
                    log.write("%s 已到点，判定完成" % label)
                    return True, "用时 %02d:%02d" % (int(now - t0) // 60,
                                                    int(now - t0) % 60), False
                if timeout > 0 and now - t0 > timeout:
                    log.write("%s 超过时限 %s，强制结束本步"
                              % (label, timeout_desc(step.timeout_minutes)), "WARN")
                    return False, "超时（%s）" % timeout_desc(step.timeout_minutes), False

        proc = None
        names = self._track_names(step)
        game_names = self._game_names(step)
        script_names = self._script_names(step)
        # 启动前已存在的同名映像进程：后续「脚本仍在运行」判定与清理时排除它们，
        # 避免把用户自己开的同名程序误当成本步骤的脚本
        self._baseline_pids = set()
        try:
            if step.type == "exe" and not step.path.strip().lower().endswith(".lnk"):
                self._baseline_pids = _pids_by_exe_path(step.path)
        except Exception:
            self._baseline_pids = set()
        try:
            wd = self._workdir(step)
            is_lnk = (step.type == "exe"
                      and step.path.strip().lower().endswith(".lnk"))
            if is_lnk and not step.use_cmd:
                if not (names or script_names or game_names):
                    log.write("%s 快捷方式启动时必须在步骤里填写「进程名」才能判定结束"
                              % label, "ERROR")
                    return False, "快捷方式启动缺少进程名", False
                os.startfile(step.path.strip())     # 快捷方式：按进程名跟踪
                log.write("%s 通过快捷方式启动（按进程名跟踪：%s）"
                          % (label, ", ".join(script_names or names or game_names)))
            else:
                popen_kw = {}
                if step.finish == "log" and not step.log_file:
                    popen_kw["stdout"] = subprocess.PIPE
                    popen_kw["stderr"] = subprocess.STDOUT
                elif step.type in ("python", "bat") or (step.use_cmd and step.type == "exe"):
                    # Python / 批处理 / 经 cmd 启动的步骤收集输出，报错能直接进日志
                    popen_kw["stdout"] = subprocess.PIPE
                    popen_kw["stderr"] = subprocess.STDOUT
                proc = subprocess.Popen(self._popen_arg(step), cwd=wd or None,
                                        creationflags=CREATE_NO_WINDOW,
                                        env=_child_env(), **popen_kw)
                log.write("%s 启动 PID=%d%s" % (label, proc.pid,
                                                "（经 cmd.exe）" if step.use_cmd and step.type == "exe" else ""))
        except Exception as e:
            log.write("%s 启动失败：%s" % (label, e), "ERROR")
            return False, "启动失败：%s" % e, False

        # stdout 采集（log 判定未指定外部日志文件时；python / bat 步骤也采集输出）
        lines: list[str] = []
        reader = None
        if proc is not None and proc.stdout is not None:
            try:
                reader = threading.Thread(target=self._drain, args=(proc, lines),
                                          daemon=True)
                reader.start()
            except Exception:
                reader = None

        seen_proc = False
        seen_win = False
        seen_game = False
        seen_script = False          # 真正观察到脚本存活过（≥ SCRIPT_CONFIRM_SECONDS）才算出现过
        proc_rc = None               # 启动进程的退出码（首次观察到退出后记录）
        grace_warned = False
        last_progress_log = 0.0

        while True:
            if self.cancel.is_set():
                cancel_waited = True
                break
            elapsed = time.time() - t0
            if proc is not None and proc_rc is None:
                rc_now = proc.poll()
                if rc_now is not None:
                    proc_rc = rc_now
            lifetime = (self._proc_lifetime(proc, elapsed)
                        if (proc is not None and proc_rc is not None) else elapsed)
            alive = self._alive(step, proc, names) if step.finish != "fixed" else True
            if step.finish == "fixed":
                if time.time() - t0 >= max(1.0, step.fixed_minutes * 60):
                    log.write("%s 固定时长 %.1f 分钟已到，判定完成"
                              % (label, step.fixed_minutes))
                    break
            elif step.finish == "window":
                hits = windows_by_title(step.window_keyword)
                if hits:
                    seen_win = True
                elif seen_win:
                    log.write("%s 窗口「%s」已关闭，判定完成"
                              % (label, step.window_keyword))
                    break
                elif proc is not None and proc.poll() is not None and not alive:
                    log.write("%s 进程已退出且窗口未出现，按完成处理" % label)
                    break
            elif step.finish == "log":
                if step.log_file:
                    if self._marker_in_file(step.log_file, step.log_marker):
                        log.write("%s 日志出现标记「%s」，判定完成"
                                  % (label, step.log_marker))
                        break
                elif step.log_marker in "\n".join(lines):
                    log.write("%s 输出出现标记「%s」，判定完成" % (label, step.log_marker))
                    break
            elif step.finish == "script_closed":
                game_running = bool(_running_names(game_names)) if game_names else False
                script_alive = self._script_alive(step, proc, script_names)
                if script_alive and elapsed >= SCRIPT_CONFIRM_SECONDS:
                    seen_script = True
                if not script_alive:
                    act, txt = self._script_exit_result(proc, proc_rc, lifetime,
                                                        seen_script)
                    if act == "fail":
                        log.write("%s %s" % (label, txt), "ERROR")
                        self._cleanup_all(step, proc)
                        return False, txt, False
                    if act == "done":
                        log.write("%s %s" % (label, txt))
                        break
            elif step.finish == "game_closed":
                if game_names:
                    game_running = bool(_running_names(game_names))
                    script_alive = self._script_alive(step, proc, script_names)
                    if game_running:
                        seen_game = True
                    if script_alive and elapsed >= SCRIPT_CONFIRM_SECONDS:
                        seen_script = True
                    if (seen_game and not game_running
                            and elapsed >= GAME_DWELL_SECONDS):
                        log.write("%s 游戏进程已退出（%s），判定完成"
                                  % (label, step.game_process_name))
                        break
                    if not game_running and not script_alive:
                        if (proc is not None and proc_rc not in (None, 0)
                                and lifetime < STARTUP_FAIL_SECONDS):
                            log.write("%s 启动后立即退出（返回码 %s）"
                                      % (label, proc_rc), "ERROR")
                            self._cleanup_all(step, proc)
                            return False, "启动后立即退出（返回码 %s）" % proc_rc, False
                        if (proc is not None and not seen_game
                                and elapsed >= GAME_DWELL_SECONDS):
                            log.write("%s 未发现游戏进程 %s 且脚本已退出，判定完成"
                                      % (label, step.game_process_name))
                            break
                        if proc is None and seen_script:
                            log.write("%s 脚本进程已退出，判定完成" % label)
                            break
                else:
                    # 未填游戏进程名：退回按启动的脚本进程退出
                    script_alive = self._script_alive(step, proc, script_names)
                    if script_alive and elapsed >= SCRIPT_CONFIRM_SECONDS:
                        seen_script = True
                    if not script_alive:
                        act, txt = self._script_exit_result(proc, proc_rc, lifetime,
                                                            seen_script)
                        if act == "fail":
                            log.write("%s %s" % (label, txt), "ERROR")
                            self._cleanup_all(step, proc)
                            return False, txt, False
                        if act == "done":
                            log.write("%s 进程退出，判定完成" % label)
                            break
            elif step.finish == "game_or_script_closed":
                game_running = bool(_running_names(game_names)) if game_names else False
                script_alive = self._script_alive(step, proc, script_names)
                if game_running:
                    seen_game = True
                if script_alive and elapsed >= SCRIPT_CONFIRM_SECONDS:
                    seen_script = True
                if (game_names and seen_game and not game_running
                        and elapsed >= GAME_DWELL_SECONDS):
                    log.write("%s 游戏进程已退出（%s），判定完成"
                              % (label, step.game_process_name))
                    break
                if not script_alive:
                    act, txt = self._script_exit_result(proc, proc_rc, lifetime,
                                                        seen_script)
                    if act == "fail":
                        if game_running or seen_game:
                            # 脚本虽秒退，但游戏确实起来过：按脚本退出判完成
                            act, txt = "done", "脚本进程已退出（返回码 %s），判定完成" % proc_rc
                        else:
                            log.write("%s %s" % (label, txt), "ERROR")
                            self._cleanup_all(step, proc)
                            return False, txt, False
                    if act == "done":
                        log.write("%s %s" % (label, txt))
                        break
            elapsed = time.time() - t0
            if timeout > 0 and elapsed > timeout:
                log.write("%s 超过时限 %s，强制结束本步并继续下一步"
                          % (label, timeout_desc(step.timeout_minutes)), "WARN")
                self._cleanup_all(step, proc)
                return True, "超时（%s）已强制结束并继续" % timeout_desc(step.timeout_minutes), True
            if elapsed - last_progress_log >= 300:
                last_progress_log = elapsed
                log.write("%s 仍在运行，已等待 %.0f 分钟" % (label, elapsed / 60))
            if self.cancel.wait(1.0):
                cancel_waited = True
                break

        if cancel_waited:
            log.write("%s 收到停止请求，结束进程并保留断点" % label, "WARN")
            self._cleanup_all(step, proc)
            return False, "已取消（断点已保存，可继续）", False

        # 旧版「完成后清理残留窗口/进程」（兼容保留）
        if step.close_windows:
            self._cleanup(step, proc)
            log.write("%s 已清理残留窗口/进程" % label)
        # 参考 ScriptChainer：按开关关闭脚本进程 / 游戏进程
        if step.kill_script_after_done:
            killed = self._kill_script(step, proc)
            log.write("%s 已关闭脚本进程%s"
                      % (label, "：" + "、".join(killed) if killed else "（已不在运行）"))
        if step.kill_game_after_done:
            killed = self._kill_game(step)
            log.write("%s 已关闭游戏进程%s"
                      % (label, "：" + "、".join(killed) if killed else "（已不在运行）"))
        return True, "用时 %02d:%02d" % (int(time.time() - t0) // 60,
                                        int(time.time() - t0) % 60), False

    def _alive(self, step: ScriptStep, proc, names: list[str]) -> bool:
        if proc is not None and proc.poll() is None:
            return True
        if names and _running_names(names):
            return True
        return False

    def _drain(self, proc, lines: list[str]) -> None:
        try:
            raw = proc.stdout
            if raw is None:
                return
            for chunk in iter(raw.readline, b""):
                try:
                    text = chunk.decode("utf-8")
                except UnicodeDecodeError:
                    try:
                        text = chunk.decode("gbk")
                    except UnicodeDecodeError:
                        text = chunk.decode("utf-8", "replace")
                for ln in text.splitlines():
                    lines.append(ln)
                    log.write("  [输出] %s" % ln)
        except Exception:
            pass

    def _marker_in_file(self, path: str, marker: str) -> bool:
        p = os.path.expandvars(os.path.expanduser(path.strip()))
        if not marker or not os.path.isfile(p):
            return False
        try:
            with open(p, "rb") as f:
                f.seek(max(0, os.path.getsize(p) - 256 * 1024))
                data = f.read()
            for enc in ("utf-8", "gbk"):
                try:
                    return marker in data.decode(enc, "ignore")
                except Exception:
                    continue
        except OSError:
            pass
        return False

    def _cleanup(self, step: ScriptStep, proc) -> None:
        """旧版 close_windows 清理（兼容保留）：结束启动进程与按进程名跟踪的目标。"""
        if proc is not None and proc.poll() is None:
            kill_tree(proc.pid)
        if step.finish == "window" and step.window_keyword:
            close_windows_by_title(step.window_keyword)
        for n in self._track_names(step):
            try:
                subprocess.run(["taskkill", "/F", "/IM", n if n.endswith(".exe") else n + ".exe"],
                               creationflags=CREATE_NO_WINDOW,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=15)
            except Exception:
                pass

    def _cleanup_all(self, step: ScriptStep, proc) -> None:
        """超时强制结束 / 用户停止：清理启动进程、脚本子进程与游戏进程。"""
        if step.finish == "window" and step.window_keyword:
            close_windows_by_title(step.window_keyword)
        if proc is not None:
            if proc.poll() is None:
                kill_tree(proc.pid)
            else:
                self._kill_script(step, proc)   # 启动进程已退出：清理残留子进程
        elif self._script_names(step):
            kill_by_names(self._script_names(step))
        if self._track_names(step):
            kill_by_names(self._track_names(step))
        if self._game_names(step):
            kill_by_names(self._game_names(step))

    def _post_action(self) -> None:
        pass  # 完成后动作由 GUI 侧按配置执行（关机/睡眠需要用户可取消的宽限）


# ---------------------------------------------------------------- 定时触发


def parse_schedule_time(text: str) -> tuple[int, int]:
    try:
        hh, mm = str(text or "02:00").split(":")
        return max(0, min(23, int(hh))), max(0, min(59, int(mm)))
    except (TypeError, ValueError):
        return 2, 0


def due_for_schedule(cfg: dict) -> bool:
    """今天到达定时点且尚未触发过 → True。"""
    a = automation_cfg(cfg)
    if not a.get("schedule_enabled"):
        return False
    hh, mm = parse_schedule_time(a.get("schedule_time"))
    st = load_state()
    today = time.strftime("%Y-%m-%d")
    if st.get("last_schedule_fire") == today:
        return False
    now = time.localtime()
    return (now.tm_hour, now.tm_min) >= (hh, mm)


def mark_schedule_fired() -> None:
    st = load_state()
    st["last_schedule_fire"] = time.strftime("%Y-%m-%d")
    save_state(st)


# ---------------------------------------------------------------- 命令行直跑


def _find_chain(cfg: dict, name: str) -> dict | None:
    chains = automation_cfg(cfg).get("chains", [])
    for c in chains:
        if isinstance(c, dict) and (c.get("name") == name or not name):
            return c
    return None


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


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="日常检查器 · 自动化脚本链（命令行直跑）")
    ap.add_argument("--chain", default="", help="链名（缺省取第一条链）")
    ap.add_argument("--resume", action="store_true", help="从断点继续（默认从头运行）")
    args = ap.parse_args(argv)
    cfg = core.load_config()
    chain = _find_chain(cfg, args.chain)
    if not chain:
        print("未找到脚本链：%s" % (args.chain or "(空)"))
        return 2
    cancel = threading.Event()
    log.set_sink(print)
    runner = ChainRunner(chain, cancel, resume=args.resume,
                         step_delay=step_delay_seconds(cfg))
    summary = runner.run()
    print("结束：%s" % summary["status"])
    if summary["status"] == "done":
        ok, detail, kind = chain_relay.execute_post_action(chain, cfg)
        if kind != "none":
            print("结束后操作：%s" % detail)
    return 0 if summary["status"] == "done" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
