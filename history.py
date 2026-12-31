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


# ---- 导出检查记录（v1.10.44）：把最近 MAX_RUNS 次历史导出成 CSV / 文本 ----
CSV_HEADER = ["时间", "状态", "耗时(秒)", "已完成", "未完成", "存疑", "异常"]


def _row_of(r: dict) -> list:
    errs = _names(r.get("folder_errors"))
    failed = _names(r.get("failed"))
    susp = _names(r.get("suspicious"))
    ok = _names(r.get("success"))
    if errs:
        status = "异常"
    elif failed:
        status = "未完成"
    elif susp:
        status = "存疑"
    else:
        status = "全部完成"
    try:
        elapsed = max(0, int(r.get("elapsed") or 0))
    except (TypeError, ValueError):
        elapsed = 0
    return [str(r.get("time") or ""), status, str(elapsed),
            "、".join(ok), "、".join(failed), "、".join(susp), "、".join(errs)]


def export_rows(data: dict | None = None) -> list:
    """把全部历史整理成表格行（新的在前）：每行对应 CSV_HEADER 一列。"""
    runs = (data if data is not None else load()).get("runs") or []
    return [_row_of(r) for r in reversed(runs) if isinstance(r, dict)]


def export_csv(path: str, data: dict | None = None) -> int:
    """导出全部历史为 CSV（UTF-8 带 BOM，Excel / WPS 直接打开不乱码）；返回条数。"""
    import csv
    rows = export_rows(data)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(CSV_HEADER)
        w.writerows(rows)
    return len(rows)


def export_text(path: str, data: dict | None = None) -> int:
    """导出全部历史为可读文本；返回条数。"""
    rows = export_rows(data)
    lines = ["日常检查记录（共 %d 次，新的在前）" % len(rows), ""]
    for row in rows:
        t, status, elapsed, ok, failed, susp, errs = row
        lines.append("%s  %s  用时 %s 秒" % (t, status, elapsed or "0"))
        if ok:
            lines.append("  已完成：%s" % ok)
        if failed:
            lines.append("  未完成：%s" % failed)
        if susp:
            lines.append("  存疑：%s" % susp)
        if errs:
            lines.append("  异常：%s" % errs)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines).rstrip("\n") + "\n")
    return len(rows)


def export_to(path: str, data: dict | None = None) -> tuple:
    """按扩展名导出：.txt → 文本，其余（含无扩展名）→ CSV 并补 .csv。

    返回 (实际写入路径, 条数)。
    """
    p = str(path or "").strip()
    if not p:
        raise ValueError("未指定导出路径")
    if p.lower().endswith(".txt"):
        return p, export_text(p, data)
    if not p.lower().endswith(".csv"):
        p += ".csv"
    return p, export_csv(p, data)


# ---------------------------------------------------------------- 单次检查报告（v1.10.46）

def build_report_md(run: dict) -> str:
    """把一次检查 run 生成 Markdown 报告文本（失败 / 存疑 / 目录错误的明细）。"""
    r = run if isinstance(run, dict) else {}
    succ = [str(x) for x in (r.get("success") or [])]
    fails = [str(x) for x in (r.get("failed") or [])]
    susps = [str(x) for x in (r.get("suspicious") or [])]
    errs = [str(x) for x in (r.get("folder_errors") or [])]
    n_total = len(succ) + len(fails)
    lines = [
        "# 日常检查报告",
        "",
        "- 时间：%s" % str(r.get("time") or "—"),
        "- 用时：%s" % fmt_elapsed(r.get("elapsed")),
        "- 结果：成功 %d · 未完成 %d · 存疑 %d · 目录异常 %d"
        % (len(succ), len(fails), len(susps), len(errs)),
    ]
    if n_total:
        lines.append("- 完成率：%.1f%%" % (100.0 * len(succ) / n_total))
    lines += ["", "## 未完成（%d）" % len(fails)]
    lines += (["- %s" % x for x in fails] or ["- 无"])
    lines += ["", "## 存疑（%d）" % len(susps)]
    lines += (["- %s" % x for x in susps] or ["- 无"])
    lines += ["", "## 目录异常（%d）" % len(errs)]
    lines += (["- %s" % x for x in errs] or ["- 无"])
    lines += ["", "## 已完成（%d）" % len(succ)]
    lines += (["- %s" % x for x in succ] or ["- 无"])
    return "\n".join(lines) + "\n"


def build_report_csv(run: dict) -> str:
    """把一次检查 run 生成 CSV（游戏名, 结果）。结果：已完成/未完成/存疑/目录异常。"""
    r = run if isinstance(run, dict) else {}
    rows = [("游戏", "结果")]
    for x in (r.get("success") or []):
        rows.append((str(x), "已完成"))
    for x in (r.get("failed") or []):
        rows.append((str(x), "未完成"))
    for x in (r.get("suspicious") or []):
        rows.append((str(x), "存疑"))
    for x in (r.get("folder_errors") or []):
        rows.append((str(x), "目录异常"))
    out = []
    for name, res in rows:
        n = ("\"" + name.replace("\"", "\"\"") + "\"") if ("," in name or "\"" in name or "\n" in name) else name
        out.append("%s,%s" % (n, res))
    return "\n".join(out) + "\n"
