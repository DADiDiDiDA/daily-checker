# -*- coding: utf-8 -*-
"""开机自启动（HKCU Run 键）。绿色便携：删掉 exe 后改路径即可，不写任何系统服务。"""

from __future__ import annotations

import os
import shlex
import sys

try:
    import winreg
except Exception:                                      # 非 Windows
    winreg = None

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "DailyChecker"
# v1.5.0 之前误用了更新器的值名，两个程序会互相覆盖同一个 Run 项。
LEGACY_VALUE_NAME = "AutomateUpdater"


def migrate_legacy_value() -> bool:
    """只在旧值确实指向本程序时迁移到新值名，避免误删更新器的自启项。"""
    if winreg is None:
        return False
    try:
        import winreg as wr
        with wr.OpenKey(wr.HKEY_CURRENT_USER, RUN_KEY) as k:
            try:
                legacy, _ = wr.QueryValueEx(k, LEGACY_VALUE_NAME)
            except FileNotFoundError:
                return False
            if "dailychecker" not in str(legacy or "").lower():
                return False
            # 已经写在新值名下就只删旧值，避免重复
            try:
                wr.QueryValueEx(k, VALUE_NAME)
            except FileNotFoundError:
                wr.SetValueEx(k, VALUE_NAME, 0, wr.REG_SZ, str(legacy))
        with wr.OpenKey(wr.HKEY_CURRENT_USER, RUN_KEY, 0, wr.KEY_SET_VALUE) as k:
            wr.DeleteValue(k, LEGACY_VALUE_NAME)
        return True
    except Exception:
        return False


def app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def launch_command(silent: bool = True) -> str:
    """生成自启命令行：打包版直接跑 exe，源码版用 pythonw 跑 app.py。"""
    flag = " --tray" if silent else ""
    if getattr(sys, "frozen", False):
        return f'"{os.path.abspath(sys.executable)}"{flag}'
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    runner = pyw if os.path.exists(pyw) else sys.executable
    script = os.path.join(app_dir(), "app.py")
    return f'"{runner}" "{script}"{flag}'


def _command_target(value: str) -> str:
    """从 Run 键值里取出被启动的程序路径；解析不出来返回空串。"""
    s = str(value or "").strip()
    if not s:
        return ""
    try:
        parts = shlex.split(s, posix=False)
    except ValueError:
        parts = s.split()
    if not parts:
        return ""
    return str(parts[0]).strip('"').strip("'")


def current_value() -> str:
    """返回有效的自启命令；程序被搬走/删除后按「未开启」处理。

    Run 键里留着一个指向旧路径的命令时，开关看着是开的，开机却什么都不会
    启动。这里只拒绝「绝对路径 + 文件已不存在」这一种确定失效的情况；
    相对命令、解析失败的旧格式一律沿用原值，避免误判。
    """
    if winreg is None:
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            v, _ = winreg.QueryValueEx(k, VALUE_NAME)
        raw = str(v or "")
        target = _command_target(raw)
        if target and os.path.isabs(target) and not os.path.exists(target):
            return ""
        return raw
    except Exception:
        return ""


def is_enabled() -> bool:
    return bool(current_value())


def enable(silent: bool = True) -> bool:
    if winreg is None:
        return False
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.SetValueEx(k, VALUE_NAME, 0, winreg.REG_SZ, launch_command(silent))
        return True
    except Exception:
        return False


def disable() -> bool:
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, VALUE_NAME)
        return True
    except FileNotFoundError:
        return True
    except Exception:
        return False


def set_enabled(on: bool, silent: bool = True) -> bool:
    return enable(silent) if on else disable()


def repair(silent: bool = True) -> bool:
    """便携自愈：程序被移动到新位置后，把 Run 键里的旧路径改写成当前路径。

    返回 True 表示做了改写；不需要改写 / 自启本来就是关的返回 False。
    移动 exe 后若不改这里，开机仍会尝试启动旧路径（不存在则失败），
    而界面开关因为读的是同一把键，会一直显示「开」却什么也没启动。
    """
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            v, _ = winreg.QueryValueEx(k, VALUE_NAME)
    except FileNotFoundError:
        return False                          # 自启本来就关，无需修
    except Exception:
        return False
    raw = str(v or "")
    target = _command_target(raw)
    if not target:
        return False
    cur = os.path.abspath(sys.executable) if getattr(sys, "frozen", False) \
        else os.path.join(app_dir(), "app.py")
    # 路径没变才不写。必须拿「命令里是否已含当前程序自身路径」判断：
    # 源码模式下第一个 token 是 pythonw.exe，和 app.py 永远不相等，
    # 用 token 相等判断会漏判，导致每次启动都重写一遍注册表。
    if os.path.normcase(cur) in os.path.normcase(raw):
        return False
    # 只重写「绝对路径 + 指向本程序类型」的条目，避免把别的程序的自启项改坏
    low = os.path.normcase(str(raw))
    if not (("dailychecker" in low and ".exe" in low) or "app.py" in low):
        return False
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.SetValueEx(k, VALUE_NAME, 0, winreg.REG_SZ,
                              launch_command(silent))
        return True
    except Exception:
        return False
