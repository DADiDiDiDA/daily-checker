# -*- coding: utf-8 -*-
"""Windows 系统状态探针（队列守卫 / 异常取证 / ACE 清理用，纯标准库）。

只做只读探测与 best-effort 清理，不依赖 PySide6，也不参与业务判定：
- session_state()：当前桌面会话是否被锁定 / 断开；
- foreground_info() / window_list()：当前前台窗口与可见顶层窗口（exe + 标题）；
- ace_state() / ace_stop()：ACE 反作弊（AntiCheatExpert）服务与内核驱动驻留状态；
- capture_screen()：桌面截屏（PIL，失败返回原因，不抛异常）。

非 Windows 环境一律返回安全的空结果，调用方无需再判断平台。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

TITLE_MAX = 40

WTS_STATE_TEXT = {
    0: "活动", 1: "已连接", 2: "连接查询", 3: "影子", 4: "已断开",
    5: "空闲", 6: "监听", 7: "重置", 8: "关闭", 9: "初始化",
}

SERVICE_STATE_TEXT = {
    1: "已停止", 2: "启动中", 3: "停止中", 4: "运行中",
    5: "继续中", 6: "暂停中", 7: "已暂停",
}

# ACE 反作弊的「残留」判定只盯三类：两个进程服务 + 游戏运行期才装入的内核驱动
# ACE-CORE*（实测昨晚事件日志里的 ACE-CORE106010071 / ACE-CORE206010071）。
# 其他 ACE-*（ACE-BASE / ACE-BOOT 等）是常驻引导组件，不当作残留、也不去停。
_ACE_FIXED_NAMES = ("AntiCheatExpert Protection", "AntiCheatExpert Service")
_ACE_DRIVER_PREFIX = "ace-core"


# ==================== 基础信息 ====================

def is_admin() -> bool:
    """当前进程是否管理员（停止 ACE 服务/驱动需要）。"""
    if os.name != "nt":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def is_elevated() -> bool:
    """程序要求管理员运行：非 Windows 视为满足；Windows 检查管理员令牌。"""
    if os.name != "nt":
        return True
    return is_admin()


def elevation_command(extra_args=None) -> tuple:
    """以管理员身份重启本程序所需的 (exe, 参数行)（v1.10.53）。

    打包版：当前 exe + 原参数；源码版：当前 Python 解释器 + app.py + 原参数。"""
    args = [str(a) for a in (sys.argv[1:] if extra_args is None else extra_args)]
    if getattr(sys, "frozen", False):
        return os.path.abspath(sys.executable), subprocess.list2cmdline(args)
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py")
    return os.path.abspath(sys.executable), subprocess.list2cmdline([script] + args)


def relaunch_as_admin(extra_args=None) -> tuple:
    """用 ShellExecuteW("runas") 以管理员身份重新启动本程序：返回 (ok, 说明)。

    打包版已由 exe 清单（uac_admin）强制提权，这里主要服务源码方式运行
    （python app.py）与极少数清单未生效的场景；用户取消 UAC 返回失败。"""
    if os.name != "nt":
        return True, ""
    exe, params = elevation_command(extra_args)
    try:
        import ctypes
        shell32 = ctypes.windll.shell32
        try:
            shell32.ShellExecuteW.restype = ctypes.c_void_p
            shell32.ShellExecuteW.argtypes = [
                ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int]
        except Exception:
            pass
        rc = shell32.ShellExecuteW(None, "runas", exe, params, os.getcwd(), 1)
        val = int(rc or 0)
        if val > 32:
            return True, ""
        if val == 5:
            return False, "用户取消了 UAC 提权（ShellExecuteW 返回 5）"
        return False, "ShellExecuteW 返回 %d（启动失败）" % val
    except Exception as e:
        return False, str(e)


def _clip(text, n: int = TITLE_MAX) -> str:
    s = str(text or "").replace("\r", " ").replace("\n", " ").strip()
    if len(s) > n:
        s = s[: n - 1] + "…"
    return s


def _pid_exe(pid: int) -> str:
    """PID → 可执行文件名（失败返回空串）。"""
    if not pid or os.name != "nt":
        return ""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        h = k32.OpenProcess(0x1000, False, int(pid))   # QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(520)
            size = wintypes.DWORD(520)
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value)
        finally:
            k32.CloseHandle(h)
    except Exception:
        pass
    return ""


def _hwnd_title(user32, hwnd) -> str:
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, buf, 256)
        return str(buf.value or "").strip()
    except Exception:
        return ""


# ==================== 前台窗口 / 可见窗口 ====================

def foreground_info() -> dict:
    """当前前台窗口：{"hwnd", "pid", "exe", "title"}；取不到时 pid=0。"""
    out = {"hwnd": 0, "pid": 0, "exe": "", "title": ""}
    if os.name != "nt":
        return out
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                     ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return out
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        out["hwnd"] = int(hwnd or 0)
        out["pid"] = int(pid.value or 0)
        out["exe"] = _pid_exe(out["pid"])
        out["title"] = _clip(_hwnd_title(user32, hwnd))
    except Exception:
        pass
    return out


def window_list(limit: int = 10) -> list:
    """可见顶层窗口（按 Z 序，最前在前）：[{"pid", "exe", "title"}]。"""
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
        exe_cache = {}

        def _cb(hwnd, _lparam):
            try:
                if len(out) >= max(1, int(limit)):
                    return False
                if not (user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, 4)):
                    return True
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                p = int(pid.value or 0)
                exe = exe_cache.get(p)
                if exe is None:
                    exe = _pid_exe(p)
                    exe_cache[p] = exe
                title = _clip(_hwnd_title(user32, hwnd))
                if exe or title:
                    out.append({"pid": p, "exe": exe, "title": title})
            except Exception:
                pass
            return True

        user32.EnumWindows(EnumProc(_cb), 0)
    except Exception:
        pass
    return out


# ==================== 会话锁定 / 断开 ====================

def session_state():
    """返回 (locked, detail)：locked=True 表示锁屏 / 会话断开 / 输入桌面不可访问。

    两个信号任一异常即判 locked（只用于告警，不参与任务判定）：
      1) WTSQuerySessionInformationW(WTSConnectState) 非 0（0=活动）；
      2) OpenInputDesktop 失败（锁屏、UAC 安全桌面、屏保锁定等）。
    """
    if os.name != "nt":
        return False, "非 Windows"
    reasons = []
    probed = False
    try:
        import ctypes
        from ctypes import wintypes
        wts = ctypes.windll.wtsapi32
        wts.WTSQuerySessionInformationW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
        wts.WTSQuerySessionInformationW.restype = wintypes.BOOL
        wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
        buf = ctypes.c_void_p()
        n = wintypes.DWORD(0)
        ok = wts.WTSQuerySessionInformationW(0, -1, 8, ctypes.byref(buf), ctypes.byref(n))  # WTSConnectState
        probed = True
        if ok and buf.value and n.value >= 4:
            try:
                state = ctypes.cast(buf, ctypes.POINTER(ctypes.c_int)).contents.value
            finally:
                wts.WTSFreeMemory(buf)
            if state != 0:
                reasons.append("会话连接状态=%s" % WTS_STATE_TEXT.get(state, str(state)))
    except Exception:
        pass
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        h = user32.OpenInputDesktop(0, False, 0x0001)   # DESKTOP_READOBJECTS
        probed = True
        if not h:
            reasons.append("输入桌面不可访问（锁屏或安全桌面）")
        else:
            user32.CloseDesktop(h)
    except Exception:
        pass
    if reasons:
        return True, "；".join(reasons)
    if not probed:
        return False, "未知（探针不可用）"
    return False, "会话活动"


# ==================== ACE 反作弊残留 ====================

def _ace_service_names() -> list:
    """注册表中存在的 ACE 相关服务/驱动名：进程服务在前，内核驱动在后。"""
    if os.name != "nt":
        return []
    found = set()
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                           r"SYSTEM\CurrentControlSet\Services")
        i = 0
        while True:
            try:
                n = winreg.EnumKey(k, i)
                i += 1
            except OSError:
                break
            low = str(n).lower()
            if low.startswith(_ACE_DRIVER_PREFIX):
                found.add(n)
    except Exception:
        pass
    out = []
    for n in _ACE_FIXED_NAMES:
        hit = next((x for x in found if x.lower() == n.lower()), None)
        if hit:
            out.append(hit)
    for n in sorted(found):
        if n not in out:
            out.append(n)
    return out


def _advapi():
    import ctypes
    from ctypes import wintypes
    adv = ctypes.windll.advapi32

    class SERVICE_STATUS(ctypes.Structure):
        _fields_ = [
            ("dwServiceType", wintypes.DWORD),
            ("dwCurrentState", wintypes.DWORD),
            ("dwControlsAccepted", wintypes.DWORD),
            ("dwWin32ExitCode", wintypes.DWORD),
            ("dwServiceSpecificExitCode", wintypes.DWORD),
            ("dwCheckPoint", wintypes.DWORD),
            ("dwWaitHint", wintypes.DWORD),
        ]

    H = wintypes.HANDLE
    adv.OpenSCManagerW.restype = H
    adv.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    adv.OpenServiceW.restype = H
    adv.OpenServiceW.argtypes = [H, wintypes.LPCWSTR, wintypes.DWORD]
    adv.CloseServiceHandle.argtypes = [H]
    adv.QueryServiceStatus.argtypes = [H, ctypes.POINTER(SERVICE_STATUS)]
    adv.ControlService.argtypes = [H, wintypes.DWORD, ctypes.POINTER(SERVICE_STATUS)]
    return adv, SERVICE_STATUS


def _ace_states(names) -> dict:
    """{name: dwCurrentState}；不存在/无权限的省略。"""
    out = {}
    if os.name != "nt" or not names:
        return out
    try:
        import ctypes
        adv, SERVICE_STATUS = _advapi()
        scm = adv.OpenSCManagerW(None, None, 0x0001)   # SC_MANAGER_CONNECT
        if not scm:
            return out
        try:
            for name in names:
                h = adv.OpenServiceW(scm, name, 0x0004)  # SERVICE_QUERY_STATUS
                if not h:
                    continue
                try:
                    st = SERVICE_STATUS()
                    if adv.QueryServiceStatus(h, ctypes.byref(st)):
                        out[name] = int(st.dwCurrentState)
                finally:
                    adv.CloseServiceHandle(h)
        finally:
            adv.CloseServiceHandle(scm)
    except Exception:
        pass
    return out


def ace_state() -> dict:
    """ACE 反作弊驻留状态：{"running": [names], "details": {name: 文本}, "admin": bool}。"""
    names = _ace_service_names()
    states = _ace_states(names)
    details = {}
    running = []
    for n in names:
        st = states.get(n)
        if st is None:
            continue
        details[n] = SERVICE_STATE_TEXT.get(st, str(st))
        if st != 1:            # 1 = SERVICE_STOPPED
            running.append(n)
    return {"running": running, "details": details, "admin": is_admin()}


def ace_stop(timeout: float = 5.0) -> dict:
    """best-effort 停止 ACE 服务与驱动（需管理员）。

    返回 {"attempted": [...], "stopped": [...], "failed": {name: 原因},
          "still_running": [...], "error": ""}。失败不抛异常。
    """
    res = {"attempted": [], "stopped": [], "failed": {}, "still_running": [], "error": ""}
    if os.name != "nt":
        return res
    st = ace_state()
    running = list(st.get("running") or [])
    if not running:
        return res
    res["attempted"] = list(running)
    try:
        import ctypes
        adv, SERVICE_STATUS = _advapi()
        scm = adv.OpenSCManagerW(None, None, 0x0001)
        if not scm:
            res["error"] = "打开服务管理器失败（错误码 %s）" % ctypes.get_last_error()
            res["failed"] = {n: "无权限" for n in running}
            res["still_running"] = list(running)
            return res
        try:
            for name in running:
                # 先停进程服务、再停驱动（注册表枚举已按此排序）
                h = adv.OpenServiceW(scm, name, 0x0020 | 0x0004)   # SERVICE_STOP | QUERY_STATUS
                if not h:
                    res["failed"][name] = "打开服务失败（错误码 %s）" % ctypes.get_last_error()
                    continue
                try:
                    s = SERVICE_STATUS()
                    if not adv.ControlService(h, 1, ctypes.byref(s)):   # SERVICE_CONTROL_STOP
                        res["failed"][name] = "停止请求失败（错误码 %s）" % ctypes.get_last_error()
                finally:
                    adv.CloseServiceHandle(h)
        finally:
            adv.CloseServiceHandle(scm)
    except Exception as e:
        res["error"] = str(e)
    deadline = time.time() + max(0.3, float(timeout))
    states = {}
    while True:
        states = _ace_states(running)
        left = [n for n in running if states.get(n) != 1]
        if not left or time.time() >= deadline:
            break
        time.sleep(0.25)
    res["still_running"] = [n for n in running if states.get(n) != 1]
    res["stopped"] = [n for n in running if states.get(n) == 1]
    return res


# ==================== 截屏 ====================

def capture_screen(path: str):
    """桌面截屏保存为 PNG；返回 (ok, err)。失败不抛异常（无桌面/无 Pillow）。"""
    try:
        d = os.path.dirname(os.path.abspath(path))
        if d:
            os.makedirs(d, exist_ok=True)
        from PIL import ImageGrab
        try:
            img = ImageGrab.grab(all_screens=True)
        except Exception:
            img = ImageGrab.grab()
        img.save(path, "PNG")
        return True, ""
    except Exception as e:
        return False, str(e)
