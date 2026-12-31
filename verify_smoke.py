# -*- coding: utf-8 -*-
"""一键回归冒烟（v1.10.46）：ruff + 文档一致性 + 关键纯逻辑 / 诊断包断言。

用法：``py -3.15 verify_smoke.py [--no-lint] [--no-docs]``
不启动界面、不读写真实配置（诊断包导出到临时目录）。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

ERRORS: list[str] = []


def check(name, fn):
    try:
        fn()
    except Exception as e:
        msg = "%s: %s: %s" % (name, type(e).__name__, e)
        ERRORS.append(msg)
        print("[FAIL] %s — %s" % (name, e))
    else:
        print("[ok] %s" % name)


def run_lint():
    r = subprocess.run(
        [sys.executable, "-m", "ruff", "check", ".", "--select", "F,B,E9",
         "--output-format", "concise"],
        cwd=HERE, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if "No module named ruff" in (r.stderr or ""):
        print("[skip] ruff 未安装，跳过静态检查")
        return
    if r.returncode != 0:
        raise AssertionError((r.stdout or r.stderr).strip()[:2000])


def run_docs():
    import check_docs
    issues = check_docs.collect_issues()
    if issues:
        raise AssertionError("; ".join(issues))


def smoke_version():
    import core
    if not re.fullmatch(r"\d+\.\d+\.\d+", core.APP_VERSION):
        raise AssertionError("APP_VERSION 格式异常：%r" % core.APP_VERSION)
    if not core.APP_NAME:
        raise AssertionError("APP_NAME 为空")


def smoke_core_catalog():
    import core
    if not isinstance(core.get_scan_dirs({}), list):
        raise AssertionError("get_scan_dirs 应返回 list")
    if len(core.all_games({})) < 5:
        raise AssertionError("内置游戏规则数量异常")


def smoke_history_report():
    import history
    run = {"time": "2026-01-01 10:00:00", "elapsed": 65,
           "success": ["A"], "failed": ["B"], "suspicious": [],
           "folder_errors": ["d"]}
    md = history.build_report_md(run)
    if "# 日常检查报告" not in md or "未完成（1）" not in md:
        raise AssertionError("Markdown 报告内容异常")
    csv = history.build_report_csv(run)
    if not csv.startswith("游戏,结果"):
        raise AssertionError("CSV 报告表头异常")
    if "A,已完成" not in csv or "B,未完成" not in csv:
        raise AssertionError("CSV 报告行异常")
    if history.build_report_csv({"success": ["A,1"]}).count('"A,1"') != 1:
        raise AssertionError("CSV 含逗号游戏名应加引号转义")


def smoke_queue_pure():
    import queue_engine as q
    if q.parse_hhmm("08:00") != (8, 0):
        raise AssertionError("parse_hhmm('08:00') 结果异常")
    if q.parse_hhmm("8:00") != (8, 0):
        raise AssertionError("parse_hhmm('8:00') 应兼容单位数小时")
    if q.parse_hhmm("25:00") is not None:
        raise AssertionError("parse_hhmm('25:00') 应为 None")
    if q.norm_hhmm("8:00") != "08:00" or q.norm_hhmm("24:00") is not None:
        raise AssertionError("norm_hhmm 结果异常")
    now = 1767225600.0
    if q.latest_refresh_point(now, "08:00") > now:
        raise AssertionError("latest_refresh_point 不应大于 now")
    if q.next_refresh_point(now, "08:00") <= now:
        raise AssertionError("next_refresh_point 应大于 now")
    if not isinstance(q.default_queue_cfg(), dict):
        raise AssertionError("default_queue_cfg 应返回 dict")


def smoke_diag_redact():
    import diag
    if "secret" in diag.redact("https://oapi.dingtalk.com/robot/send?access_token=secret"):
        raise AssertionError("redact 未遮蔽 access_token")
    masked = diag._mask_obj({"webhook": "https://x", "token": "t", "keep": 1})
    if masked["webhook"] != "***" or masked["token"] != "***" or masked["keep"] != 1:
        raise AssertionError("_mask_obj 脱敏异常")
    if not diag.default_export_path().endswith(".zip"):
        raise AssertionError("default_export_path 应以 .zip 结尾")


def smoke_diag_collect():
    import diag
    tmp = tempfile.mkdtemp(prefix="dc_diag_")
    try:
        out = diag.collect(os.path.join(tmp, "diag.zip"))
        with zipfile.ZipFile(out) as z:
            names = z.namelist()
            if "info.txt" not in names or "config_summary.json" not in names:
                raise AssertionError("诊断包缺少 info.txt / config_summary.json")
            info = z.read("info.txt").decode("utf-8")
            if diag.APP_NAME not in info or diag.app_version() not in info:
                raise AssertionError("info.txt 缺少应用名或版本号")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    args = set(sys.argv[1:])
    print("== 日常检查器 一键回归冒烟 ==")
    if "--no-docs" not in args:
        check("文档一致性", run_docs)
    if "--no-lint" not in args:
        check("ruff (F,B,E9)", run_lint)
    check("版本号", smoke_version)
    check("内置规则与扫描目录", smoke_core_catalog)
    check("检查报告导出", smoke_history_report)
    check("队列时间纯函数", smoke_queue_pure)
    check("诊断脱敏", smoke_diag_redact)
    check("诊断包导出", smoke_diag_collect)
    if ERRORS:
        print("\n结果：%d 项失败" % len(ERRORS))
        return 1
    print("\n结果：全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
