# -*- coding: utf-8 -*-
"""Windows .lnk 快捷方式解析（纯 ctypes 调 IShellLinkW，不依赖 pywin32 / PowerShell）。

队列任务与程序库条目允许填 .lnk 快捷方式：真正启动前先解析出目标程序路径，
这样仍能用 subprocess 拿到 PID 做完成判定 / 进程树清理（直接 Popen .lnk 会报
WinError 193）。解析失败时返回空串，由调用方给出可读的错误提示。
"""

from __future__ import annotations

import ctypes
import uuid
from ctypes import wintypes
from typing import Optional

_CLSID_SHELL_LINK = "{00021401-0000-0000-C000-000000000046}"
_IID_ISHELL_LINK_W = "{000214F9-0000-0000-C000-000000000046}"
_IID_IPERSIST_FILE = "{0000010b-0000-0000-C000-000000000046}"

_COINIT_APARTMENTTHREADED = 0x2
_CLSCTX_INPROC_SERVER = 0x1

_S_OK = 0
_S_FALSE = 1
_RPC_E_CHANGED_MODE = -2147417850  # 0x80010106


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]


def _guid(text: str) -> _GUID:
    g = _GUID()
    ctypes.memmove(ctypes.byref(g), uuid.UUID(text).bytes_le, 16)
    return g


def _vtable_fn(ptr, index: int, restype, *argtypes):
    """从 COM 接口指针取出第 index 个虚函数（第一个参数固定为 this 指针）。"""
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0]
    fn_addr = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[index]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_addr)


def resolve_shortcut(path: str) -> Optional[str]:
    """解析 .lnk 指向的目标程序路径；不是 .lnk 时原样返回；失败返回 None。"""
    if not path:
        return None
    if not str(path).lower().endswith(".lnk"):
        return path
    ole32 = ctypes.windll.ole32
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                       wintypes.DWORD, ctypes.c_void_p,
                                       ctypes.POINTER(ctypes.c_void_p)]
    ole32.CoCreateInstance.restype = ctypes.c_long

    hr_init = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
    need_uninit = hr_init in (_S_OK, _S_FALSE)
    link = ctypes.c_void_p()
    persist = ctypes.c_void_p()
    try:
        clsid = _guid(_CLSID_SHELL_LINK)
        iid = _guid(_IID_ISHELL_LINK_W)
        hr = ole32.CoCreateInstance(ctypes.byref(clsid), None, _CLSCTX_INPROC_SERVER,
                                    ctypes.byref(iid), ctypes.byref(link))
        if hr != 0 or not link.value:
            return None
        try:
            # IShellLinkW -> IPersistFile::QueryInterface
            qi = _vtable_fn(link, 0, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)
            iid_pf = _guid(_IID_IPERSIST_FILE)
            if qi(link, ctypes.byref(iid_pf), ctypes.byref(persist)) != 0 or not persist.value:
                return None
            try:
                load = _vtable_fn(persist, 5, ctypes.c_long, wintypes.LPCWSTR, wintypes.DWORD)
                if load(persist, os_path(path), 0) != 0:
                    return None
            finally:
                _release(persist)
            buf = ctypes.create_unicode_buffer(1024)
            # IShellLinkW::GetPath（vtable 第 3 项）
            get_path = _vtable_fn(link, 3, ctypes.c_long, wintypes.LPWSTR,
                                  ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
            if get_path(link, buf, 1024, None, 0) != 0:
                return None
            target = buf.value.strip()
            return target or None
        finally:
            _release(link)
    except Exception:
        return None
    finally:
        if need_uninit:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


def _release(ptr) -> None:
    try:
        if ptr and ptr.value:
            rel = _vtable_fn(ptr, 2, wintypes.ULONG)
            rel(ptr)
    except Exception:
        pass


def os_path(p: str) -> str:
    """转成绝对路径：IShellLinkW::Load 对相对路径依赖当前目录，先绝对化更稳。"""
    import os
    try:
        return os.path.abspath(os.path.expandvars(os.path.expanduser(str(p))))
    except Exception:
        return str(p)
