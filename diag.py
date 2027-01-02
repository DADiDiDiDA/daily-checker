# -*- coding: utf-8 -*-
"""统一诊断：日志目录、崩溃日志与一键导出诊断包（v1.10.46）。

- ``log_dir()``：本程序日志目录（config 缓存目录，队列日志 / 自动化日志在其下；
  crash.log 在 config_dir 根目录，见 ``crash_log_path()``）
- ``crash_recent()``：最近一段时间 crash.log 是否有新异常（v1.10.55，只读）
- ``install_crash_hook()``：未捕获异常追加进 <log_dir>/crash.log
  （应用入口用的是自己的 `_excepthook`，写 config_dir/crash.log，二者路径不同）
- ``collect()``：最近若干天日志 + 脱敏后的配置摘要打成 zip
- ``open_log_dir()``：资源管理器打开日志目录

命令行：``py diag.py [输出.zip]`` 直接生成诊断包并打印路径。
"""
from __future__ import annotations

import fnmatch
import json
import os
import platform
import re
import sys
import time
import traceback
import zipfile

APP_NAME = "日常检查器"
MAX_LOG_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
CRASH_MAX_BYTES = 1024 * 1024

_SECRET_KEY_RE = re.compile(
    r"(token|secret|password|passwd|webhook|ding|cookie|api[_-]?key|authorization)", re.I)
_SECRET_TEXT_RES = (
    (re.compile(r"((?:access_token|token|secret|webhook|password|passwd|api[_-]?key)=)"
                r"[^&\s\"'<>]+", re.I), r"\1***"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.I), r"\1***"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "***"),
)


def app_version() -> str:
    import core
    return core.APP_VERSION


def log_dir() -> str:
    import core
    return core.cache_dir()


def _log_candidates():
    import core
    base = log_dir()
    # v1.10.55：crash.log 实际写在 config_dir()（exe 旁 / %APPDATA% 根），不是
    # cache_dir()（…/config）。以前一键导出只扫 cache_dir，崩溃记录会漏掉。
    return [
        ("base", core.config_dir(), ("crash.log*",)),
        ("config", base, ("crash.log*", "*.log*")),
        ("queue", os.path.join(base, "queue_logs"), ("*.log", "*.log.*")),
        ("auto", os.path.join(base, "automation_logs"), ("*.log", "*.log.*")),
    ]


def crash_log_path() -> str:
    import core
    return os.path.join(core.config_dir(), "crash.log")


def crash_recent(max_age_sec: float = 86400.0) -> str:
    """最近一段时间 crash.log 有新异常则返回提示摘要，否则返回空串（v1.10.55）。

    只读不写；供启动后延迟几秒做托盘/界面提示——崩溃多数发生在无人值守时段，
    靠用户自己翻日志才能发现，等于没有发现。摘要带最后一条记录的标题行
    （===== 时间戳 =====）与文件位置。"""
    try:
        path = crash_log_path()
        st = os.stat(path)
        if time.time() - st.st_mtime > max_age_sec or st.st_size <= 0:
            return ""
        tail = ""
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(max(0, st.st_size - 2048))
            tail = f.read()
        last = ""
        for ln in reversed(tail.splitlines()):
            ln = ln.strip()
            if ln:
                last = ln
                break
        if len(last) > 200:
            last = last[:200] + "…"
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))
        return "最后记录 %s：%s（详见 %s）" % (when, last or "未知异常", path)
    except OSError:
        return ""
    except Exception:
        return ""


def _config_paths():
    import core
    return [core.config_path()]


def redact(text: str) -> str:
    for rx, rep in _SECRET_TEXT_RES:
        text = rx.sub(rep, text)
    return text


def _mask_obj(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if (isinstance(k, str) and _SECRET_KEY_RE.search(k)
                    and not isinstance(v, (dict, list))):
                out[k] = "***" if v not in (None, "", False) else v
            else:
                out[k] = _mask_obj(v)
        return out
    if isinstance(obj, list):
        return [_mask_obj(x) for x in obj]
    return obj


def default_export_path() -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    ver = app_version()
    stem = "诊断包_%s%s_%s.zip" % (APP_NAME, ("_v" + ver) if ver else "", stamp)
    desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    base = desktop if os.path.isdir(desktop) else os.path.expanduser("~")
    return os.path.join(base, stem)


def _collect_logs(cutoff: float):
    entries = []
    omitted = []
    seen = set()
    total = 0
    for tag, base, patterns in _log_candidates():
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            if not any(fnmatch.fnmatch(name, p) for p in patterns):
                continue
            path = os.path.join(base, name)
            if not os.path.isfile(path):
                continue
            real = os.path.normcase(os.path.realpath(path))
            if real in seen:
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_mtime < cutoff and "crash" not in name:
                continue
            seen.add(real)
            try:
                with open(path, "rb") as f:
                    if st.st_size > MAX_LOG_BYTES:
                        f.seek(st.st_size - MAX_LOG_BYTES)
                    data = f.read()
            except OSError as e:
                omitted.append("%s（读取失败：%s）" % (path, e))
                continue
            if total + len(data) > MAX_TOTAL_BYTES:
                omitted.append("%s（超出诊断包总大小上限）" % path)
                continue
            total += len(data)
            text = data.decode("utf-8", errors="replace")
            entries.append(("logs/%s/%s" % (tag, name), redact(text).encode("utf-8")))
    return entries, omitted


def _collect_configs():
    out = {}
    for path in _config_paths():
        try:
            with open(path, encoding="utf-8-sig") as f:
                obj = json.load(f)
            out[os.path.basename(path)] = _mask_obj(obj)
        except OSError:
            continue
        except ValueError as e:
            out[os.path.basename(path)] = {"_error": "配置不是有效 JSON：%s" % e}
    return out


def collect(out_path: str | None = None, days: int = 7) -> str:
    """把最近 ``days`` 天的日志与脱敏配置摘要打成 zip，返回 zip 路径。"""
    if not out_path:
        out_path = default_export_path()
    out_path = os.path.abspath(out_path)
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    cutoff = time.time() - max(0, days) * 86400
    entries, omitted = _collect_logs(cutoff)
    cfg = _collect_configs()
    lines = [
        "应用：%s v%s" % (APP_NAME, app_version()),
        "生成时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S"),
        "系统：%s" % platform.platform(),
        "Python：%s（frozen=%s）" % (platform.python_version(), getattr(sys, "frozen", False)),
        "可执行文件：%s" % sys.executable,
        "日志目录：%s" % log_dir(),
        "收集日志：%d 个文件" % len(entries),
    ]
    lines += ["  - %s" % arc for arc, _ in entries]
    if omitted:
        lines += ["未收集："] + ["  - %s" % x for x in omitted]
    lines.append("配置摘要已脱敏（token / webhook / password / secret 等字段替换为 ***）。")
    info = "\n".join(lines) + "\n"
    tmp = out_path + ".tmp"
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("info.txt", info)
            z.writestr("config_summary.json",
                       json.dumps(cfg, ensure_ascii=False, indent=2))
            for arc, data in entries:
                z.writestr(arc, data)
        os.replace(tmp, out_path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return out_path


def install_crash_hook(component: str = "") -> None:
    """未捕获异常写进 <log_dir>/crash.log，再交回原钩子照常输出。"""
    if getattr(sys, "_diag_crash_hook", False):
        return
    sys._diag_crash_hook = True
    prev = sys.excepthook

    def _hook(exc_type, exc, tb):
        try:
            text = "".join(traceback.format_exception(exc_type, exc, tb))
            path = os.path.join(log_dir(), "crash.log")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            try:
                if os.path.getsize(path) > CRASH_MAX_BYTES:
                    os.replace(path, path + ".1")
            except OSError:
                pass
            tag = (" · " + component) if component else ""
            with open(path, "a", encoding="utf-8") as f:
                f.write("\n===== %s · v%s%s =====\n%s" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"), app_version(), tag,
                    redact(text)))
        except Exception:
            pass
        if prev is not None:
            try:
                prev(exc_type, exc, tb)
            except Exception:
                pass

    sys.excepthook = _hook


def open_log_dir() -> bool:
    d = log_dir()
    try:
        os.makedirs(d, exist_ok=True)
        os.startfile(d)
        return True
    except Exception:
        return False


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    out = args[0] if args else None
    print(collect(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
