# -*- coding: utf-8 -*-
"""推送通知模板统一入口（v1.10.50）。

把「日常检查 4 条 + 队列执行 4 条」的模板定义、读写与预览集中到一处，
供设置页「编辑推送信息」对话框使用：
- 日常检查：异常监控 / 存疑提醒 / 日常检测 / 日常汇总（沿用 core 模板）；
- 队列执行：整轮汇总 / 单任务结果 / 队列执行已完成 / 程序日常已完成（automation）。
"""
from __future__ import annotations

import time

import automation
import core


# ---------------------------- 样例数据（仅用于预览） ----------------------------

_SAMPLE_RESULT = {
    "success": ["原神", "星铁", "绝区零"],
    "failed": ["明日方舟"],
    "suspicious": {"崩坏三": 1},
    "folder_errors": {"1999": {"on_error"}},
}

_QUEUE_ENTRIES = [
    {"name": "原神", "status": "done", "detail": "完成",
     "started_at": "2026-01-01 01:00:00", "ended_at": "2026-01-01 01:05:00",
     "elapsed_sec": 300, "attempt": 1},
    {"name": "星铁", "status": "failed", "detail": "失败待处理",
     "started_at": "2026-01-01 01:05:00", "ended_at": "2026-01-01 01:09:00",
     "elapsed_sec": 240, "attempt": 2},
    {"name": "绝区零", "status": "skipped", "detail": "未执行：本周期已完成",
     "started_at": "", "ended_at": "", "elapsed_sec": 0, "attempt": 0},
]

_QUEUE_ENTRY_DONE = _QUEUE_ENTRIES[0]

_DAILY_DONE_INFO = {
    "game": "原神",
    "task": "原神",
    "match_ts": time.time() - 600,
    "checked_ts": time.time(),
    "detail": "原神日常已完成！",
}


def _sample_result() -> dict:
    return {k: (v.copy() if isinstance(v, dict) else list(v))
            for k, v in _SAMPLE_RESULT.items()}


# ---------------------------- 预览渲染 ----------------------------

def _daily_preview(cfg: dict, key: str, text: str) -> str:
    eng = core.Engine(cfg)
    eng.state = {"games": {g.name: 3 for g in core.all_games(cfg)}}
    res = _sample_result()
    if key == "error":
        builtin = eng.build_error_message(res)
        frag = eng._error_fragments(res)
    elif key == "suspicious":
        builtin = eng.build_suspicious_message(res["suspicious"])
        frag = eng._suspicious_fragments(res)
    elif key == "daily":
        builtin = eng.build_daily_message(res["success"], res["failed"])
        frag = eng._daily_fragments(res)
    else:
        builtin = eng.build_summary_message(res["failed"],
                                            list(res["folder_errors"].keys()),
                                            res["suspicious"])
        frag = eng._summary_fragments(res)
    if not text or text == core.DEFAULT_NOTIFY_TEMPLATES.get(key, ""):
        return builtin
    return core.render_notify_template(text, frag)


def _with_template(cfg: dict, field: str, text: str, fn) -> str:
    """临时把 text 写进 automation.notify[field] 渲染预览，不落盘。"""
    n = automation.notify_cfg(cfg)
    old = n.get(field)
    n[field] = text
    try:
        return fn()
    finally:
        if old is None:
            n.pop(field, None)
        else:
            n[field] = old


def _queue_summary_preview(cfg: dict, text: str) -> str:
    def _render():
        now = time.time()
        return automation.render_queue_notify_text(
            cfg, "手动", "done", now - 600, now, _QUEUE_ENTRIES)
    return _with_template(cfg, "template", text, _render)


def _queue_step_preview(cfg: dict, text: str) -> str:
    def _render():
        return automation.render_step_notify_text(
            cfg, "队列执行", "手动", "第 1/20 项「原神」", "原神",
            "done", 300, "完成", when=time.time() - 60, index=1, attempt=1)
    return _with_template(cfg, "step_template", text, _render)


def _queue_done_preview(cfg: dict, text: str) -> str:
    def _render():
        return automation.render_queue_done_notify_text(
            cfg, _QUEUE_ENTRY_DONE, 3, 20, 1)
    return _with_template(cfg, "done_template", text, _render)


def _daily_done_preview(cfg: dict, text: str) -> str:
    def _render():
        return automation.render_program_daily_notify_text(cfg, _DAILY_DONE_INFO)
    return _with_template(cfg, "daily_done_template", text, _render)


# ---------------------------- 模板注册表 ----------------------------

_QUEUE_SUMMARY_VARS = automation.NOTIFY_VARS + (
    "{已执行}", "{总数}", "{进度}", "{成功}", "{失败}")
_QUEUE_DONE_VARS = ("{名称}", "{状态}", "{已执行}", "{总数}", "{进度}", "{序号}",
                    "{用时}", "{尝试次数}", "{说明}", "{日期}", "{时间}")
_DAILY_DONE_VARS = ("{游戏}", "{任务}", "{命中时间}", "{检查时间}", "{详情}")


def _daily_spec(key: str) -> dict:
    info = core.NOTIFY_TEMPLATE_INFO[key]
    return {
        "key": key,
        "group": "日常检查",
        "label": info["label"],
        "desc": "；".join(f"{name}：{desc}" for name, desc in info["placeholders"]),
        "placeholders": tuple("{" + name + "}" for name, _ in info["placeholders"]),
        "default": info["default"],
        "get": lambda cfg, k=key: core.get_notify_templates(cfg).get(k, ""),
        "set": lambda cfg, text, k=key: core.set_notify_template(cfg, k, text),
        "preview": lambda cfg, text, k=key: _daily_preview(cfg, k, text),
    }


SPECS = [
    _daily_spec("error"),
    _daily_spec("suspicious"),
    _daily_spec("daily"),
    _daily_spec("summary"),
    {
        "key": "queue_summary",
        "group": "队列执行",
        "label": "整轮汇总",
        "desc": "整轮队列结束时发送；支持 {已执行}/{总数}/{进度}/{成功}/{失败}",
        "placeholders": _QUEUE_SUMMARY_VARS,
        "default": automation.DEFAULT_NOTIFY_TEMPLATE,
        "get": lambda cfg: automation.notify_cfg(cfg).get(
            "template") or automation.DEFAULT_NOTIFY_TEMPLATE,
        "set": lambda cfg, text: automation.set_notify_template_value(
            cfg, "template", text, automation.DEFAULT_NOTIFY_TEMPLATE),
        "preview": _queue_summary_preview,
    },
    {
        "key": "queue_step",
        "group": "队列执行",
        "label": "单任务结果",
        "desc": "通用自动化步骤/单任务结果模板；队列任务的逐条完成通知请改下方「队列执行已完成」",
        "placeholders": automation.NOTIFY_STEP_VARS,
        "default": automation.DEFAULT_STEP_NOTIFY_TEMPLATE,
        "get": lambda cfg: automation.notify_cfg(cfg).get(
            "step_template") or automation.DEFAULT_STEP_NOTIFY_TEMPLATE,
        "set": lambda cfg, text: automation.set_notify_template_value(
            cfg, "step_template", text, automation.DEFAULT_STEP_NOTIFY_TEMPLATE),
        "preview": _queue_step_preview,
    },
    {
        "key": "queue_done",
        "group": "队列执行",
        "label": "队列执行已完成",
        "desc": "队列每个任务最终出结果时发送；支持 {已执行}/{总数}/{进度}",
        "placeholders": _QUEUE_DONE_VARS,
        "default": automation.DEFAULT_DONE_NOTIFY_TEMPLATE,
        "get": lambda cfg: automation.notify_cfg(cfg).get(
            "done_template") or automation.DEFAULT_DONE_NOTIFY_TEMPLATE,
        "set": lambda cfg, text: automation.set_notify_template_value(
            cfg, "done_template", text, automation.DEFAULT_DONE_NOTIFY_TEMPLATE),
        "preview": _queue_done_preview,
    },
    {
        "key": "program_daily",
        "group": "队列执行",
        "label": "程序日常已完成",
        "desc": "任务结束后对应程序日常日志检查命中完成时发送；未完成不发",
        "placeholders": _DAILY_DONE_VARS,
        "default": automation.DEFAULT_DAILY_DONE_NOTIFY_TEMPLATE,
        "get": lambda cfg: automation.notify_cfg(cfg).get(
            "daily_done_template") or automation.DEFAULT_DAILY_DONE_NOTIFY_TEMPLATE,
        "set": lambda cfg, text: automation.set_notify_template_value(
            cfg, "daily_done_template", text, automation.DEFAULT_DAILY_DONE_NOTIFY_TEMPLATE),
        "preview": _daily_done_preview,
    },
]

_SPEC_BY_KEY = {s["key"]: s for s in SPECS}


def all_templates(cfg: dict) -> dict:
    return {s["key"]: str(s["get"](cfg) or s["default"]) for s in SPECS}


def save_value(cfg: dict, key: str, text: str) -> None:
    spec = _SPEC_BY_KEY.get(key)
    if spec is not None:
        spec["set"](cfg, text)


def save_all(cfg: dict, values: dict) -> None:
    for key, text in (values or {}).items():
        save_value(cfg, key, text)


def preview(cfg: dict, key: str, text: str) -> str:
    spec = _SPEC_BY_KEY.get(key)
    if spec is None:
        return ""
    try:
        return spec["preview"](cfg, text or spec["default"])
    except Exception as e:
        return "预览失败：%s" % e
