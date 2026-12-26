# -*- coding: utf-8 -*-
"""链级接力（v1.10.6）：标记文件、倒计时配置、启动前 / 结束后操作。

设计要点：
- 标记文件沿用参考 ScriptChainer 的路径 D:\\Application\\Automate\\Cache\\next_chain_<链名>.flag，
  可由 config.json 的 automation.relay.flag_dir 覆盖；
- 每条链独立配置 pre_action（启动前操作）与 post_action（结束后操作）：
    pre_action  = {"type": "none" | "wait_clock", "clock": "HH:MM", "past": "immediate" | "tomorrow"}
    post_action = {"type": "none" | "reboot" | "shutdown" | "next_chain" | "next_chain_reboot",
                   "next_chain": "<链名>", "delay": 0}
- 只有「成功触发下一条链」或「用户取消接力」时才清除标记；
- 本模块不依赖 PySide6，可直接被引擎、CLI 与测试调用。
"""

from __future__ import annotations

import os
import re
import subprocess
import time

CREATE_NO_WINDOW = 0x08000000
FLAG_DIR_DEFAULT = r"D:\Application\Automate\Cache"
FLAG_PREFIX = "next_chain_"
FLAG_SUFFIX = ".flag"
COUNTDOWN_DEFAULT = 10
COUNTDOWN_MIN = 3
COUNTDOWN_MAX = 300

PRE_ACTIONS = ("none", "wait_clock")
PRE_ACTION_DESC = {
    "none": "无操作",
    "wait_clock": "等待到指定时刻",
}
PAST_CHOICES = ("immediate", "tomorrow")
PAST_DESC = {
    "immediate": "已过则立即执行",
    "tomorrow": "已过则等到明天",
}
POST_ACTIONS = ("none", "reboot", "shutdown", "next_chain", "next_chain_reboot")
POST_ACTION_DESC = {
    "none": "无操作",
    "reboot": "重启",
    "shutdown": "关机",
    "next_chain": "启动下一个链（不重启）",
    "next_chain_reboot": "启动下一个链并重启",
}

CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff_\-]+$")


def safe_chain_name(name: str) -> str:
    """把链名约束为安全的文件名片段；非法返回空串。"""
    s = str(name or "").strip()
    return s if s and SAFE_NAME_RE.match(s) and len(s) <= 60 else ""


def relay_cfg(cfg: dict) -> dict:
    """取/补齐 automation.relay 段（就地补齐，浅合并安全）。"""
    a = cfg.get("automation")
    if not isinstance(a, dict):
        a = {}
        cfg["automation"] = a
    r = a.get("relay")
    if not isinstance(r, dict):
        r = {}
        a["relay"] = r
    r.setdefault("enabled", True)
    r.setdefault("flag_dir", FLAG_DIR_DEFAULT)
    r.setdefault("countdown_seconds", COUNTDOWN_DEFAULT)
    return r


def flag_dir(cfg: dict | None = None) -> str:
    if cfg is None:
        return FLAG_DIR_DEFAULT
    try:
        return str(relay_cfg(cfg).get("flag_dir") or FLAG_DIR_DEFAULT).strip() or FLAG_DIR_DEFAULT
    except Exception:
        return FLAG_DIR_DEFAULT


def countdown_seconds(cfg: dict | None = None) -> int:
    if cfg is None:
        return COUNTDOWN_DEFAULT
    try:
        val = int(relay_cfg(cfg).get("countdown_seconds") or COUNTDOWN_DEFAULT)
    except (TypeError, ValueError):
        val = COUNTDOWN_DEFAULT
    return max(COUNTDOWN_MIN, min(COUNTDOWN_MAX, val))


def flag_path(chain: str, cfg: dict | None = None) -> str:
    safe = safe_chain_name(chain)
    if not safe:
        return ""
    return os.path.join(flag_dir(cfg), FLAG_PREFIX + safe + FLAG_SUFFIX)


def write_flag(chain: str, cfg: dict | None = None) -> tuple[bool, str]:
    """原子写入「下一条链」标记；返回 (成功, 路径或错误信息)。"""
    safe = safe_chain_name(chain)
    if not safe:
        return False, "链名不合法：%s" % (chain or "")
    d = flag_dir(cfg)
    try:
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, FLAG_PREFIX + safe + FLAG_SUFFIX)
        tmp = p + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("%s\n%s\n" % (safe, time.strftime("%Y-%m-%d %H:%M:%S")))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        return True, p
    except Exception as e:
        return False, "写入标记失败：%s" % e


def read_flag(cfg: dict | None = None) -> str:
    """读取最新的有效标记（按修改时间），返回链名；无标记返回空串。"""
    d = flag_dir(cfg)
    try:
        if not os.path.isdir(d):
            return ""
        cands = []
        for fn in os.listdir(d):
            if not (fn.startswith(FLAG_PREFIX) and fn.endswith(FLAG_SUFFIX)):
                continue
            p = os.path.join(d, fn)
            if not os.path.isfile(p):
                continue
            try:
                mt = os.path.getmtime(p)
            except OSError:
                continue
            cands.append((mt, fn, p))
        if not cands:
            return ""
        cands.sort(reverse=True)
        for _mt, fn, p in cands:
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    first = (f.readline() or "").strip()
            except OSError:
                continue
            name = safe_chain_name(first)
            if name:
                return name
            # 内容损坏/为空的标记直接忽略，避免误启动意外链
        return ""
    except Exception:
        return ""


def clear_flag(chain: str = "", cfg: dict | None = None) -> int:
    """删除指定链的标记；chain 为空时删除全部标记。返回删除数量。"""
    d = flag_dir(cfg)
    try:
        if not os.path.isdir(d):
            return 0
        safe = safe_chain_name(chain)
        target = (os.path.join(d, FLAG_PREFIX + safe + FLAG_SUFFIX)
                  if safe else "")
        removed = 0
        for fn in os.listdir(d):
            if not (fn.startswith(FLAG_PREFIX) and fn.endswith(FLAG_SUFFIX)):
                continue
            p = os.path.join(d, fn)
            if target and os.path.normcase(p) != os.path.normcase(target):
                continue
            try:
                if os.path.isfile(p):
                    os.remove(p)
                    removed += 1
            except OSError:
                continue
        return removed
    except Exception:
        return 0


def pre_action(chain: dict | None) -> dict:
    """规范化链级「启动前操作」。"""
    raw = (chain or {}).get("pre_action")
    if not isinstance(raw, dict):
        raw = {}
    t = str(raw.get("type") or "none").strip()
    if t not in PRE_ACTIONS:
        t = "none"
    clock = str(raw.get("clock") or "").strip()
    m = CLOCK_RE.match(clock)
    clock = "%02d:%02d" % (int(m.group(1)), int(m.group(2))) if m and int(m.group(1)) <= 23 and int(m.group(2)) <= 59 else ""
    past = str(raw.get("past") or "immediate").strip()
    if past not in PAST_CHOICES:
        past = "immediate"
    return {"type": t, "clock": clock, "past": past}


def post_action(chain: dict | None) -> dict:
    """规范化链级「结束后操作」。"""
    raw = (chain or {}).get("post_action")
    if not isinstance(raw, dict):
        raw = {}
    t = str(raw.get("type") or "none").strip()
    if t not in POST_ACTIONS:
        t = "none"
    nxt = safe_chain_name(raw.get("next_chain"))
    try:
        delay = max(0, min(300, int(raw.get("delay") or 0)))
    except (TypeError, ValueError):
        delay = 0
    return {"type": t, "next_chain": nxt, "delay": delay}


def pre_action_desc(chain: dict | None) -> str:
    a = pre_action(chain)
    if a["type"] == "wait_clock":
        return "启动前等到 %s（%s）" % (a["clock"] or "HH:MM", PAST_DESC[a["past"]])
    return "启动前无操作"


def post_action_desc(chain: dict | None) -> str:
    a = post_action(chain)
    t = a["type"]
    if t == "next_chain" or t == "next_chain_reboot":
        base = POST_ACTION_DESC[t]
        return "%s → %s" % (base, a["next_chain"] or "未指定链")
    return POST_ACTION_DESC[t]


def power_cmd(action: str, delay: int = 0) -> list[str]:
    """返回 Windows shutdown 命令。"""
    delay = max(0, min(600, int(delay or 0)))
    flag = "/r" if action == "reboot" else "/s"
    return ["shutdown", flag, "/f", "/t", str(delay)]


def run_power_action(action: str, delay: int = 0) -> tuple[bool, str]:
    try:
        subprocess.Popen(power_cmd(action, delay), creationflags=CREATE_NO_WINDOW)
        verb = "重启" if action == "reboot" else "关机"
        return True, "已执行%s命令（延迟 %d 秒）" % (verb, delay)
    except Exception as e:
        return False, "执行电源操作失败：%s" % e


def execute_post_action(chain: dict | None, cfg: dict | None = None) -> tuple[bool, str, str]:
    """链完成后执行结束后操作。

    返回 (是否执行了动作, 说明, 动作类型 none|reboot|shutdown|next_chain)。
    「启动下一个链」只写标记，由 GUI 侧弹倒计时窗并按需启动；
    「启动下一个链并重启」写标记后立即重启，重启后由自启弹倒计时窗。
    """
    a = post_action(chain)
    t = a["type"]
    if t == "none":
        return False, "无操作", "none"
    if t == "reboot":
        clear_flag("", cfg)
        ok, detail = run_power_action("reboot", a["delay"])
        return ok, detail, "reboot"
    if t == "shutdown":
        clear_flag("", cfg)
        ok, detail = run_power_action("shutdown", a["delay"])
        return ok, detail, "shutdown"
    if not a["next_chain"]:
        return False, "结束后操作未指定下一个链，已跳过", "none"
    ok, p = write_flag(a["next_chain"], cfg)
    if not ok:
        return False, p, "none"
    if t == "next_chain_reboot":
        ok2, detail = run_power_action("reboot", a["delay"])
        return ok2, "已写标记 next_chain_%s.flag，%s" % (a["next_chain"], detail), "reboot"
    return True, "已写标记 next_chain_%s.flag，等待倒计时启动" % a["next_chain"], "next_chain"
