# -*- coding: utf-8 -*-
"""日常检查结果历史持久化（v1.10.5）。

每次检查完成把成功的游戏、未完成、存疑、异常与耗时原子写进
``config/check_history.json``，只保留最近 MAX_RUNS 次。界面实时刷新照旧，
历史只用于「最近检查历史」摘要和程序库卡片上的「最近日常结果」，
不参与当前一轮检查的判定，也不改动 core 的日报 / 无错天数逻辑。
"""
import json
import os
import time

import core

MAX_RUNS = 60
_VERSION = 1


def history_path() -> str:
    return os.path.join(core.cache_dir(), "check_history.json")


def load() -> dict:
    """读历史；文件缺失 / 损坏时返回空结构，绝不抛异常影响界面。"""
    try:
        with open(history_path(), "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("runs"), list):
            return d
    except Exception:
        pass
    return {"version": _VERSION, "runs": []}


def save(data: dict) -> bool:
    p = history_path()
    tmp = "%s.%d.tmp" % (p, os.getpid())
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def _names(v) -> list:
    if isinstance(v, dict):
        return [str(k) for k in v.keys()]
    if isinstance(v, (list, tuple, set)):
        return [str(x) for x in v]
    return []


def record(result: dict, elapsed: int = 0) -> dict | None:
    """把一轮完整检查写进历史；取消 / 致命错误不记，避免半截结果污染展示。"""
    if not isinstance(result, dict) or result.get("cancelled") or result.get("fatal"):
        return None
    entry = {
        "ts": time.time(),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed": max(0, int(elapsed or 0)),
        "success": _names(result.get("success")),
        "failed": _names(result.get("failed")),
        "suspicious": _names(result.get("suspicious")),
        "folder_errors": _names(result.get("folder_errors")),
    }
    data = load()
    runs = [r for r in data["runs"] if isinstance(r, dict)]
    runs.append(entry)
    data["version"] = _VERSION
    data["runs"] = runs[-MAX_RUNS:]
    save(data)
    return entry


def recent(n: int = 5, data: dict | None = None) -> list:
    """最近 n 次，新的在前。"""
    runs = (data if data is not None else load()).get("runs") or []
    return [r for r in reversed(runs) if isinstance(r, dict)][:max(0, int(n))]


def latest_by_game(data: dict | None = None) -> dict:
    """按游戏名取最近一次结果：{名称: {"status", "time", "ts", "detail"}}。

    状态优先级：异常 > 未完成 > 存疑 > 已完成；同一轮里同一游戏只取最高优先级。
    """
    runs = (data if data is not None else load()).get("runs") or []
    out: dict = {}
    for r in runs:
        if not isinstance(r, dict):
            continue
        ts = r.get("ts") or 0
        tstr = str(r.get("time") or "")
        errs = set(_names(r.get("folder_errors")))
        failed = set(_names(r.get("failed")))
        susp = set(_names(r.get("suspicious")))
        success = set(_names(r.get("success")))
        for name in errs:
            out[name] = {"status": "error", "time": tstr, "ts": ts, "detail": "异常"}
        for name in failed:
            if name not in errs:
                out[name] = {"status": "failed", "time": tstr, "ts": ts,
                             "detail": "日常未完成"}
        for name in susp:
            if name not in errs and name not in failed:
                out[name] = {"status": "suspicious", "time": tstr, "ts": ts,
                             "detail": "存疑"}
        for name in success:
            if name not in out:
                out[name] = {"status": "done", "time": tstr, "ts": ts,
                             "detail": "日常已完成"}
    return out


def fmt_elapsed(sec) -> str:
    try:
        s = max(0, int(sec or 0))
    except (TypeError, ValueError):
        return ""
    if s < 60:
        return "%d 秒" % s
    return "%d 分 %02d 秒" % (s // 60, s % 60)
