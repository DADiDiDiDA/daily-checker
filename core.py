# -*- coding: utf-8 -*-
"""日常检查器核心逻辑：异常监控 / 日常检测 / 存疑判定 / 钉钉通知。

移植自 OneDragon ScriptChainer 的 检查日常.py，并把「命令行一次性运行」
改成可供 GUI 调用的引擎：逐游戏扫描、状态持久化、消息构建、钉钉推送。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import shutil
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Set, Tuple

APP_ID = "DailyChecker"
APP_NAME = "日常检查器"
APP_VERSION = "1.10.40"

# ==================== 监控配置 ====================

DEFAULT_SCAN_DIRS = [r"D:\Automate"]   # 默认扫描的自动化程序根目录，可在设置里增删
TARGET_FOLDERS = ["on_error", "screencap"]
DEBUG_FOLDER_NAME = "debug"

TARGET_DESC_MAP: Dict[str, str] = {
    "on_error": "运行出错",
    "screencap": "捕获到错误截图",
}

# 程序文件夹「部分映射」：文件夹名里只要包含左侧关键词就算命中（不要求完全相等）。
# 关键词里不再保留各自动化程序共有的 MFAA 前缀，短词同样能命中 MFAAxxx 这种真实目录名。
FOLDER_NAME_MAP: Dict[str, str] = {
    # —— 非 MFAA 的自动化程序（直接放在 D:\Automate 下）——
    "BetterGI": "原神",
    "March7thAssistant": "星铁",
    "ZZZ-onedragon": "绝区零",
    "Maa_bbb": "崩坏三",
    "M9A": "1999",
    "MAA": "明日方舟",
    "MaaEnd": "终末地",
    # —— MFAA 系（关键词去除了 MFAA 前缀）——
    "Watcher-of-Realms": "潮汐守望者",
    "E7": "第七史诗",
    "Resonance": "雷索纳斯",
    "AFK-Journey": "剑与远征启程",
    "Lily-Blade": "铃兰之剑",
    "FGO": "FGO",
    "TDJ": "天地劫",
    "Dragonheir": "龙息神迹",
    "Aligames": "坎公骑冠剑",
    "Langrisser": "梦幻模拟战",
    "Kes": "卡厄思梦境",
    "Mecharashi": "钢岚",
    "Xgame": "众神派对",
}

# 默认不内置任何真实凭证：新设备必须由使用者自己填 Webhook / 加签密钥。
# （旧配置走 load_config 的浅合并，已填好的用户配置不受影响。）
DEFAULT_DING = {
    "channel": "dingtalk",
    "enabled": False,
    "webhook": "",
    "secret": "",
}

# ---------------------------------------------------------------- 额外通知（日常检查结束自动推送）
# v1.10.31：由旧的「每天首次检查后自动发送」开关升级为三档。
AUTO_NOTIFY_MODES = (
    ("daily_first", "仅每日首次"),
    ("always", "每次检查都发送"),
    ("off", "不发送"),
)
AUTO_NOTIFY_MODE_KEYS = tuple(k for k, _ in AUTO_NOTIFY_MODES)

# 通知渠道合并为一个下拉：替代原来两个独立开关（可多选组合）
NOTIFY_CHANNEL_CHOICES = (
    ("dingtalk", "仅钉钉机器人"),
    ("windows", "仅 Windows 系统通知"),
    ("both", "钉钉机器人 + 系统通知"),
    ("none", "不通知"),
)


def auto_notify_mode(cfg: dict) -> str:
    """日常检查结束后的自动推送档位；兼容旧 background.auto_notify 布尔值。"""
    bg = (cfg or {}).get("background") or {}
    mode = str(bg.get("auto_notify_mode") or "").strip()
    if mode in AUTO_NOTIFY_MODE_KEYS:
        return mode
    return "off" if not bg.get("auto_notify", True) else "daily_first"


def set_auto_notify_mode(cfg: dict, mode: str) -> str:
    """写入三档模式并同步旧 auto_notify 布尔值（供尚未迁移的调用方读取）。"""
    mode = str(mode or "").strip()
    if mode not in AUTO_NOTIFY_MODE_KEYS:
        mode = "daily_first"
    bg = (cfg or {}).setdefault("background", {})
    if not isinstance(bg, dict):
        bg = {}
        (cfg or {})["background"] = bg
    bg["auto_notify_mode"] = mode
    bg["auto_notify"] = mode != "off"
    return mode


def notify_channel_choice(chans) -> str:
    """把渠道列表归一成下拉选项 key。"""
    cs = {str(c) for c in (chans or []) if c in ("dingtalk", "windows")}
    if cs == {"dingtalk", "windows"}:
        return "both"
    if "dingtalk" in cs:
        return "dingtalk"
    if "windows" in cs:
        return "windows"
    return "none"


def channels_of_choice(choice: str) -> List[str]:
    s = str(choice or "none")
    if s == "both":
        return ["dingtalk", "windows"]
    if s in ("dingtalk", "windows"):
        return [s]
    return []


def notify_separate(cfg: dict) -> bool:
    """是否分别设置「自动化通知」与「日常检查通知」的渠道与钉钉凭据（v1.10.31）。

    显式配置优先；旧配置若已给自动化单独配过 Webhook，默认视作已分离以保留原行为。
    """
    nf = (cfg or {}).get("notify")
    if isinstance(nf, dict) and isinstance(nf.get("separate"), bool):
        return nf["separate"]
    an = ((cfg or {}).get("automation") or {}).get("notify")
    if (isinstance(an, dict)
            and str(an.get("dingtalk_source") or "") == "custom"
            and str(an.get("webhook") or "").strip()):
        return True
    return False


def set_notify_separate(cfg: dict, on: bool) -> None:
    nf = (cfg or {}).setdefault("notify", {})
    if not isinstance(nf, dict):
        nf = {}
        (cfg or {})["notify"] = nf
    nf["separate"] = bool(on)


def migrate_notify_v11031(cfg: dict) -> bool:
    """v1.10.31 通知设置迁移：补齐三档额外通知与「分别设置通知方式」开关。"""
    if not isinstance(cfg, dict):
        return False
    changed = False
    bg = cfg.get("background")
    if isinstance(bg, dict) and "auto_notify_mode" not in bg:
        bg["auto_notify_mode"] = auto_notify_mode(cfg)
        bg["auto_notify"] = bg["auto_notify_mode"] != "off"
        changed = True
    nf = cfg.get("notify")
    if not isinstance(nf, dict):
        nf = {}
        cfg["notify"] = nf
        changed = True
    if not isinstance(nf.get("separate"), bool):
        nf["separate"] = notify_separate(cfg)
        changed = True
    return changed


# ---------------------------------------------------------------- 推送模板
# 四条通知正文可在设置页「编辑推送信息」里自定义。模板用 {占位符} 插入动态清单，
# 未设置 / 与默认相同时走内置文案，保证旧配置升级后推送内容不变。
NOTIFY_TEMPLATE_KEYS = ("error", "suspicious", "daily", "summary")

NOTIFY_TEMPLATE_INFO = {
    "error": {
        "label": "异常监控",
        "placeholders": (("异常", "异常游戏清单或无异常提示"),
                         ("无错天数", "无错天数清单（为空则不显示）")),
        "default": "{异常}{无错天数}",
    },
    "suspicious": {
        "label": "存疑提醒",
        "placeholders": (("存疑", "存疑游戏清单或无存疑提示"),),
        "default": "{存疑}",
    },
    "daily": {
        "label": "日常检测",
        "placeholders": (("失败", "未完成清单（全完成时为空）"),
                         ("成功", "已完成清单")),
        "default": "{失败}{成功}",
    },
    "summary": {
        "label": "日常汇总",
        "placeholders": (("异常", "文件夹异常清单"),
                         ("日常", "日常未完成清单"),
                         ("存疑", "存疑清单")),
        "default": "{异常}\n{日常}\n{存疑}",
    },
}
DEFAULT_NOTIFY_TEMPLATES = {
    k: v["default"] for k, v in NOTIFY_TEMPLATE_INFO.items()
}


def get_notify_templates(cfg: dict) -> dict:
    """返回四条通知模板；缺省项用内置文案补齐。"""
    raw = (cfg.get("dingtalk") or {}).get("templates")
    out = dict(DEFAULT_NOTIFY_TEMPLATES)
    if isinstance(raw, dict):
        for k in NOTIFY_TEMPLATE_KEYS:
            v = raw.get(k)
            if isinstance(v, str) and v.strip():
                out[k] = v
    return out


def set_notify_template(cfg: dict, key: str, text: str) -> None:
    """写入单条模板；空串或与内置相同则移除覆盖（回到默认）。"""
    if key not in NOTIFY_TEMPLATE_KEYS:
        return
    ding = cfg.setdefault("dingtalk", {})
    tpl = ding.setdefault("templates", {})
    text = (text or "").strip()
    if text and text != DEFAULT_NOTIFY_TEMPLATES[key]:
        tpl[key] = text
    else:
        tpl.pop(key, None)
    if not tpl:
        ding.pop("templates", None)


def render_notify_template(template: str, mapping: dict) -> str:
    """把 {占位符} 换成动态清单；未知占位符原样保留，方便用户发现写错。"""
    out = template or ""
    for k, v in mapping.items():
        out = out.replace("{" + k + "}", str(v))
    return out


@dataclass
class GameConfig:
    name: str
    folder: str                       # 自动化程序根目录（程序到它下面的日志文件夹里搜关键字）
    target: str                       # 成功关键字
    extension: Optional[str]
    success_message: str


# folder 一律填「自动化程序根目录」，日志文件夹由 DEFAULT_LOG_FOLDERS / 全局设置决定。
# 旧配置里如果还填到 logs / log / debug / .log 这一层，program_dir_of() 会自动往上退一层。
DAILY_GAMES: List[GameConfig] = [
    GameConfig("原神", r"D:\Automate\BetterGI", '检查每日奖励结果："今日奖励已领取"', ".log", "原神日常已完成！"),
    GameConfig("星铁", r"D:\Automate\March7thAssistant", "每日实训奖励完成", ".log", "星铁日常已完成！"),
    GameConfig("绝区零", r"D:\Automate\ZZZ-onedragon",
               "指令[ 一条龙 ] 执行成功 返回状态 全部结束|应用已完成 活跃度奖励",
               None, "绝区零日常已完成！"),
    GameConfig("崩坏三", r"D:\Automate\Maa_bbb", "所有任务都已完成", ".log", "崩坏三日常已完成！"),
    GameConfig("1999", r"D:\Automate\M9A", "任务已全部完成", ".log", "1999日常已完成！"),
    GameConfig("明日方舟", r"D:\Automate\MAA", "任务已全部完成！", ".log", "明日方舟日常已完成！"),
    GameConfig("终末地", r"D:\Automate\MaaEnd",
               'Tasker.Task.Succeeded] [details={"entry":"DailyRewardStart"',
               ".log", "终末地日常已完成！"),
    GameConfig("潮汐守望者", r"D:\Automate\My-maawork\MFAAWatcher-of-Realms", "任务已全部完成！", ".log", "潮汐守望者日常已完成！"),
    GameConfig("第七史诗", r"D:\Automate\My-maawork\MFAAE7", "任务已全部完成！", ".log", "第七史诗日常已完成！"),
    GameConfig("钢岚", r"D:\Automate\My-maawork\MFAAMecharashi", "任务已全部完成！", ".log", "钢岚日常已完成！"),
    GameConfig("雷索纳斯", r"D:\Automate\My-maawork\MFAAResonance", "任务已全部完成！", ".log", "雷索纳斯日常已完成！"),
    GameConfig("剑与远征启程", r"D:\Automate\My-maawork\MFAAAFK-Journey", "任务已全部完成！", ".log", "剑与远征启程日常已完成！"),
    GameConfig("铃兰之剑", r"D:\Automate\My-maawork\MFAALily-Blade", "任务已全部完成！", ".log", "铃兰之剑日常已完成！"),
    GameConfig("FGO", r"D:\Automate\My-maawork\MFAAFGO", "任务已全部完成！", ".log", "FGO日常已完成！"),
    GameConfig("天地劫", r"D:\Automate\My-maawork\MFAATDJ", "任务已全部完成！", ".log", "天地劫日常已完成！"),
    GameConfig("龙息神迹", r"D:\Automate\My-maawork\MFAADragonheir", "任务已全部完成！", ".log", "龙息神迹日常已完成！"),
    GameConfig("坎公骑冠剑", r"D:\Automate\My-maawork\MFAAAligames", "任务已全部完成！", ".log", "坎公骑冠剑日常已完成！"),
    GameConfig("梦幻模拟战", r"D:\Automate\My-maawork\MFAALangrisser", "任务已全部完成！", ".log", "梦幻模拟战日常已完成！"),
    GameConfig("卡厄思梦境", r"D:\Automate\My-maawork\MFAAKes", "任务已全部完成！", ".log", "卡厄思梦境日常已完成！"),
    GameConfig("众神派对", r"D:\Automate\My-maawork\MFAAXgame", "任务已全部完成！", ".log", "众神派对日常已完成！"),
]

# ---------------------------------------------------------------- 常见二游日常刷新时间默认表
# 口径：中国国服官方日常 / 合约刷新时间（UTC+8），联网核实；多时点取最晚主日常节点。
# 用途：队列导入、刷新点等待及未填 refresh_time 的队列项兜底；队列项已填的 refresh_time 优先。
DAILY_REFRESH_TIMES: Dict[str, str] = {
    # 00:00
    "坎公骑冠剑": "00:00",
    "饼干人王国": "00:00",
    "梦幻模拟战": "00:00",
    "潮汐守望者": "00:00",
    "铃兰之剑": "00:00",
    "少女前线": "00:00",
    "碧蓝航线": "00:00",
    "绯色回响": "00:00",
    # 02:00
    "卡厄思梦境": "02:00",
    # 03:00
    "第七史诗": "03:00",
    "交错战线": "03:00",
    # 04:00
    "原神": "04:00",
    "星铁": "04:00",
    "绝区零": "04:00",
    "崩坏三": "04:00",
    "明日方舟": "04:00",
    "终末地": "04:00",
    "明日方舟：终末地": "04:00",
    "FGO": "04:00",
    "蔚蓝档案": "04:00",
    "碧蓝档案": "04:00",
    "鸣潮": "04:00",
    "白荆回廊": "04:00",
    "尘白禁区": "04:00",
    "未定事件簿": "04:00",
    "世界之外": "04:00",
    "崩坏学园2": "04:00",
    # 05:00
    "1999": "05:00",
    "重返未来：1999": "05:00",
    "钢岚": "05:00",
    "天地劫": "05:00",
    "雷索纳斯": "05:00",
    "龙息神迹": "05:00",
    "战双帕弥什": "05:00",
    "少女前线2：追放": "05:00",
    "阴阳师": "05:00",
    "无期迷途": "05:00",
    "深空之眼": "05:00",
    "公主连结Re:Dive": "05:00",
    "赛马娘": "05:00",
    "闪耀！优俊少女": "05:00",
    "恋与深空": "05:00",
    "光与夜之恋": "05:00",
    "时空中的绘旅人": "05:00",
    "如鸢": "05:00",
    "恋与制作人": "05:00",
    # 08:00
    "剑与远征启程": "08:00",
    "众神派对": "08:00",
    "棕色尘埃2": "08:00",
}


def game_daily_refresh_time(name: str) -> str:
    """按程序 / 游戏名称返回默认日常刷新时间（HH:MM；未收录返回空串）。"""
    return DAILY_REFRESH_TIMES.get(str(name or "").strip(), "")


DEFAULT_LOG_THRESHOLD_MB = 10
# 早期版本给 FGO / 潮汐守望者 / 钢岚 单独调过阈值（21 / 16 / 12）。现在统一成 10：
# 新设备上所有游戏都是 10；老配置里已经存下的单游戏阈值视为用户手动设置，原样保留。
DEFAULT_GAME_THRESHOLDS: Dict[str, int] = {}

# 「日志文件夹判定」：只在「自动化程序根目录」下的这几个文件夹里找关键字 / 检查目标文件，
# 每个文件夹只读顶层文件，不递归子目录，也不扫描程序里的其它文件夹。
# 注意：这里看的是自动化程序（BetterGI / MAA / MFAA 等）自己写出来的日志，不是游戏的日志。
DEFAULT_LOG_FOLDERS = ["logs", "log", "debug", ".log"]

# 首页关注列表的排序方式（默认：已修复倒数第二、存疑最后）
SUMMARY_SORTS = [
    ("state", "未完成优先"),
    ("name", "按名称"),
    ("fixed_last", "已修复置底"),
    ("default", "默认顺序"),
]
DEFAULT_SUMMARY_SORT = "state"

# 日常完成判断方式（v1.10.26：全部只核对「当日日志」）
# 说明文字要写清「看哪些文件 / 比什么 / 以什么为准」，别只写「关键词匹配」
METHODS = [
    ("keyword", "关键字（当日日志）",
     "只打开修改时间是当天的日志文件（.log 等）读全文，"
     "内容里出现该游戏的完成关键字即算完成；旧日期的日志不参与判定。"),
    ("log_today", "当日有新日志",
     "不读日志内容：自动化程序的日志文件夹里只要有一个修改时间是当天的日志就算完成。"),
    ("file_exists", "特定文件当日已生成",
     "不读日志内容：目录里存在指定文件名的文件、且修改时间是当天，才算完成。"
     "文件名写在规则里（「判定规则」页编辑规则时填）。"),
]
# 兼容旧配置里的方式 key：keyword_today / file_today 仍被接受，语义同当日版
METHOD_KEYS = tuple(k for k, _, _ in METHODS) + ("keyword_today", "file_today")
# 一句话版（列表/卡片里用，详细规则见 METHODS 的第三条与每行「匹配规则」）
FILE_METHODS = ("file_exists", "file_today")
DEFAULT_METHOD = "keyword"
# 方式短名（用于规则编辑器与规则列表的标签）
METHOD_SHORT = {
    "keyword": "当日关键词",
    "keyword_today": "当日关键词",
    "log_today": "当日新日志",
    "file_exists": "当日文件",
    "file_today": "当日文件",
}


def canonical_method(m: str) -> str:
    """把旧方式 key 归一到当前三种（keyword_today→keyword，file_today→file_exists）。"""
    m = str(m or "").strip()
    if m == "keyword_today":
        return "keyword"
    if m == "file_today":
        return "file_exists"
    return m if m in ("keyword", "log_today", "file_exists") else DEFAULT_METHOD


def canonical_methods(methods) -> List[str]:
    if isinstance(methods, str):
        methods = [methods]
    out: List[str] = []
    for m in methods or []:
        c = canonical_method(m)
        if c not in out:
            out.append(c)
    return out or [DEFAULT_METHOD]


# ==================== 判定规则库 ====================
# 规则 = 「怎么判断日常完成」：判定方式（可多选）+ 关键字 / 文件名 + 可选扩展名覆盖。
# 游戏只决定「看哪个自动化程序目录」，规则本身可以给多款游戏共用（例：MAA 系十几个
# 游戏都是「自动化程序日志里出现『任务已全部完成！』」）。改一条规则，引用的游戏全部跟着变。

BUILTIN_RULES: List[Dict] = [
    {"id": "r_genshin", "name": "原神 · 今日奖励已领取",
     "methods": ["keyword"], "keyword": '检查每日奖励结果："今日奖励已领取"',
     "file_target": "", "ext": "",
     "note": "BetterGI 日志里打印这一行即算完成"},
    {"id": "r_hsr", "name": "星铁 · 每日实训已完成",
     "methods": ["keyword"], "keyword": "每日实训已完成",
     "file_target": "", "ext": "",
     "advanced": True, "scan_folder": r"userdata\logs",
     "note": "March7thAssistant 把日志写在 userdata\\logs 里，这条规则只查那个目录"},
    {"id": "r_zzz", "name": "绝区零 · 一条龙/活跃度完成",
     "methods": ["keyword"],
     "keyword": "指令[ 一条龙 ] 执行成功 返回状态 全部结束|应用已完成 活跃度奖励",
     "file_target": "", "ext": ".txt",
     "advanced": True, "scan_folder": ".log",
     "note": "ZZZ-onedragon 的真实日志在 .log\\log.txt（不是 .log 后缀）："
             "一条龙整轮收尾写「指令[ 一条龙 ] 执行成功 返回状态 全部结束」，"
             "活跃度奖励写完写「应用已完成 活跃度奖励」，任一命中即可。"},
    {"id": "r_bbb", "name": "崩坏三 · 所有任务都已完成",
     "methods": ["keyword"], "keyword": "所有任务都已完成",
     "file_target": "", "ext": "",
     "note": "Maa_bbb 收尾日志"},
    {"id": "r_maa", "name": "通用 · 任务完成（M9A / MAA）",
     "methods": ["keyword"],
     "keyword": "任务已全部完成|停止前状态：SUCCEEDED",
     "file_target": "", "ext": "",
     "note": "M9A / MAA / MFAA 系列脚本通用的完成标记（多个关键字用 | 分隔，任一命中即可）："
             "手动运行时写「任务已全部完成」；队列自动运行（--autostart）成功时写"
             "「停止前状态：SUCCEEDED」（失败写 FAILED / NOT_STARTED 不会命中）"},
    {"id": "r_endfield", "name": "终末地 · 日常奖励领取成功",
     "methods": ["keyword"],
     "keyword": 'Tasker.Task.Succeeded] [details={"entry":"DailyRewardStart"',
     "file_target": "", "ext": "",
     "note": "MaaEnd（MXU）日志里日常奖励 DailyRewards 子任务成功时的 MaaFW 事件行"
             "（entry=DailyRewardStart + Tasker.Task.Succeeded）；"
             "MXU_KILLPROC 只是 MXU 启动时注册自定义动作的名字，每次启动都会打印，不能当完成标记"},
]

# 内置游戏默认引用的规则；自定义游戏由界面显式指定
DEFAULT_RULE_MAP: Dict[str, str] = {
    "原神": "r_genshin",
    "星铁": "r_hsr",
    "绝区零": "r_zzz",
    "崩坏三": "r_bbb",
    "1999": "r_maa",
    "明日方舟": "r_maa",
    "终末地": "r_endfield",
    "潮汐守望者": "r_maa",
    "第七史诗": "r_maa",
    "钢岚": "r_maa",
    "雷索纳斯": "r_maa",
    "剑与远征启程": "r_maa",
    "铃兰之剑": "r_maa",
    "FGO": "r_maa",
    "天地劫": "r_maa",
    "龙息神迹": "r_maa",
    "坎公骑冠剑": "r_maa",
    "梦幻模拟战": "r_maa",
    "卡厄思梦境": "r_maa",
    "众神派对": "r_maa",
}


def game_config(name: str, cfg: Optional[dict] = None) -> Optional[GameConfig]:
    """按游戏名取定义（先内置，再用户自定义）。"""
    for g in all_games(cfg):
        if g.name == name:
            return g
    return None


def all_games(cfg: Optional[dict] = None) -> List[GameConfig]:
    """全部游戏：内置清单 + 用户在界面里添加的游戏（同名覆盖内置）。

    「程序检查规则」页移除过的程序记在 check.removed_games（内置也能移除），
    这里统一过滤掉，免得移除后又被内置清单补回来。
    """
    out = list(DAILY_GAMES)
    if not cfg:
        return out
    ck = cfg.get("check") or {}
    removed = set(_removed_raw(cfg))
    for d in (ck.get("custom_games") or []):
        if not isinstance(d, dict):
            continue
        name = str(d.get("name") or "").strip()
        if not name:
            continue
        ext = str(d.get("ext") or "").strip() or None
        g = GameConfig(name=name,
                       folder=str(d.get("folder") or "").strip(),
                       target=str(d.get("keyword") or d.get("target") or "").strip(),
                       extension=ext,
                       success_message=str(d.get("success_message") or "").strip()
                       or f"{name}日常已完成！")
        out = [x for x in out if x.name != name] + [g]
    if removed:
        # 放在最后过滤：自定义游戏里若还留着同名的旧条目，也不能漏出来
        out = [g for g in out if g.name not in removed]
    return out



def _game_dir_of_path(raw: str) -> str:
    """把任务 / 程序路径归一成「程序所在目录」：带后缀的文件取 dirname，目录原样。"""
    p = str(raw or "").strip().strip('"').strip("'")
    if not p:
        return ""
    try:
        p = os.path.normpath(p)
    except Exception:
        return ""
    try:
        if os.path.isdir(p):
            return p
    except OSError:
        pass
    base = os.path.basename(p)
    return os.path.dirname(p) if os.path.splitext(base)[1] else p


def match_game_by_path(cfg: Optional[dict], paths) -> str:
    """按程序路径 / 所在文件夹反查检查清单里的游戏名（v1.10.27）。

    队列任务的显示名和检查项目不一定同名（用户可能把任务叫「原神日常」，
    程序库条目也可能用自己的命名），此时用路径兜底：
      1) 路径落在某款游戏的程序目录之下 → 取最长（最具体）的游戏目录；
      2) 否则从程序目录向上找 1~2 层文件夹名套「文件夹关键词映射」
         （容器目录如 My-maawork 跳过，避免把未知子目录误挂到「明日方舟」）。
    找不到返回空串。
    """
    if not cfg or not paths:
        return ""
    games = all_games(cfg)
    names = {g.name for g in games}
    if not names:
        return ""
    dirs = []
    for g in games:
        for f in (g.folder, program_dir_of(g.folder, cfg)):
            s = str(f or "").strip()
            if s:
                dirs.append((os.path.normcase(os.path.normpath(s)), g.name))
    folder_map = get_folder_map(cfg)
    excludes = get_scan_excludes(cfg)
    for raw in paths:
        d = _game_dir_of_path(str(raw or ""))
        if not d:
            continue
        dn = os.path.normcase(d)
        best = None
        for base, gname in dirs:
            if dn == base or dn.startswith(base + os.sep):
                if best is None or len(base) > len(best[0]):
                    best = (base, gname)
        if best is not None:
            return best[1]
        cur = d
        for _ in range(2):
            base_name = os.path.basename(cur)
            if not base_name:
                break
            if not _has_hit_subdir(cur, folder_map, excludes):
                mapped = resolve_folder_name(base_name, folder_map)
                if mapped in names:
                    return mapped
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    return ""


def match_game_name(cfg: Optional[dict], names, paths=None) -> str:
    """在检查清单里按候选名（任务名 / 关联程序名 / 程序库条目名）找匹配的游戏名。

    v1.10.26：队列用日志判定当日是否完成时，需要把队列任务对应到检查项目。
    先精确匹配（去首尾空白），再忽略大小写与首尾空白匹配；
    v1.10.27：名字都匹配不上时按程序路径 / 文件夹关键词映射兜底（见
    `match_game_by_path`），找不到返回空串。
    """
    games = all_games(cfg)
    by_name = {g.name: g.name for g in games}
    cands = [str(n).strip() for n in (names or []) if str(n or "").strip()]
    for c in cands:
        if c in by_name:
            return by_name[c]
    low = {g.name.strip().lower(): g.name for g in games}
    for c in cands:
        hit = low.get(c.lower())
        if hit:
            return hit
    return match_game_by_path(cfg, paths) if paths else ""

def _norm_rule(raw: dict) -> dict:
    """补齐一条规则的字段，丢掉不认识的判定方式。"""
    methods = raw.get("methods")
    if isinstance(methods, str):
        methods = [methods]
    methods = canonical_methods([m for m in (methods or []) if m in METHOD_KEYS])
    return {
        "id": str(raw.get("id") or "").strip(),
        "name": str(raw.get("name") or "").strip() or "未命名规则",
        "methods": methods,
        "keyword": str(raw.get("keyword") or "").strip(),
        "file_target": str(raw.get("file_target") or "").strip(),
        "ext": str(raw.get("ext") or "").strip(),
        "note": str(raw.get("note") or "").strip(),
        # ---- 高级规则（v1.7.15）----
        # advanced=True 时不再套「日志文件夹判定」那套 logs/log/debug/.log，
        # 只查 scan_folder 里写的目录（相对路径按自动化程序根目录展开）。
        "advanced": bool(raw.get("advanced")),
        "scan_folder": str(raw.get("scan_folder") or "").strip(),
    }


# ==================== 高级规则：自定义扫描文件夹 ====================
# 有的自动化程序把日志放进嵌套目录（例：March7thAssistant → userdata\logs），
# 通用的「程序根目录 + logs/log/debug/.log」找不到。高级规则让规则自己带目录：
#   scan_folder 支持相对路径（相对自动化程序根目录）、绝对路径、%ENV% 变量，
#   多条用 ; 或换行分隔，按顺序去重。
RULE_FOLDER_SEPS = (";", "\n", "|")


def rule_is_advanced(rule: Optional[dict]) -> bool:
    """这条规则是不是「自带扫描文件夹」的高级规则（打开了但没填目录算没开）。"""
    if not rule or not rule.get("advanced"):
        return False
    return bool(str(rule.get("scan_folder") or "").strip())


def split_rule_folders(raw) -> List[str]:
    """把 scan_folder 拆成多条目录（保持书写顺序，去掉空项与重复）。"""
    text = str(raw or "")
    for sep in RULE_FOLDER_SEPS[1:]:
        text = text.replace(sep, RULE_FOLDER_SEPS[0])
    out: List[str] = []
    seen = set()
    for part in text.split(RULE_FOLDER_SEPS[0]):
        p = part.strip().strip('"').strip("'")
        if not p:
            continue
        key = p.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def resolve_rule_folder(name: str, program_dir: str) -> str:
    """把规则里写的一条目录解析成绝对路径：相对路径按自动化程序根目录展开。"""
    p = os.path.expandvars(os.path.expanduser(str(name or "").strip()))
    if not p:
        return ""
    if not os.path.isabs(p):
        p = os.path.join(program_dir or "", p)
    return os.path.normpath(p) if p else ""


def rule_scan_folders(rule: Optional[dict], program_dir: str) -> List[str]:
    """高级规则解析出的绝对目录列表；不是高级规则或没填目录时返回空列表。"""
    if not rule_is_advanced(rule):
        return []
    out: List[str] = []
    seen = set()
    for name in split_rule_folders(rule.get("scan_folder")):
        p = resolve_rule_folder(name, program_dir)
        if not p:
            continue
        key = os.path.normcase(p)
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def get_rules(cfg: Optional[dict] = None) -> List[dict]:
    """规则库：配置里有就用配置的，否则用内置规则（v1.7.2 起 6 条）。"""
    stored = ((cfg or {}).get("check") or {}).get("rules")
    if isinstance(stored, list):
        rules = [_norm_rule(r) for r in stored if isinstance(r, dict)]
        rules = [r for r in rules if r["id"]]
        if rules:
            return rules
    return [_norm_rule(r) for r in BUILTIN_RULES]


def get_rule(cfg: Optional[dict], rule_id: str) -> Optional[dict]:
    rid = str(rule_id or "").strip()
    if not rid:
        return None
    return next((r for r in get_rules(cfg) if r["id"] == rid), None)


def new_rule_id(cfg: Optional[dict] = None, base: str = "r") -> str:
    used = {r["id"] for r in get_rules(cfg)}
    n = 1
    while f"{base}{n}" in used:
        n += 1
    return f"{base}{n}"


def save_rule(cfg: dict, rule: dict) -> dict:
    """新增或更新一条规则（按 id），返回落库后的规则。"""
    ck = cfg.setdefault("check", {})
    rules = [dict(r) for r in get_rules(cfg)]
    r = _norm_rule(rule)
    if not r["id"]:
        r["id"] = new_rule_id(cfg)
    for i, old in enumerate(rules):
        if old["id"] == r["id"]:
            rules[i] = r
            break
    else:
        rules.append(r)
    ck["rules"] = rules
    return r


def delete_rule(cfg: dict, rule_id: str) -> bool:
    """删掉一条规则；还有游戏在用时拒绝（返回 False）。"""
    if rule_usage(cfg, rule_id):
        return False
    rules = [r for r in get_rules(cfg) if r["id"] != rule_id]
    if len(rules) == len(get_rules(cfg)):
        return False
    cfg.setdefault("check", {})["rules"] = rules
    return True


def _legacy_rule_id(cfg: dict, game_name: str) -> str:
    """旧配置里的单游戏方式：如果和某条规则的判定方式、文件名、关键字完全一致，
    就直接认作引用了那条规则（界面里显示成规则，不再是一笔糊涂账）。"""
    ck = cfg.get("check") or {}
    methods_all = ck.get("methods")
    if not isinstance(methods_all, dict) or game_name not in methods_all:
        return ""
    raw = methods_all[game_name]
    ms = [raw] if isinstance(raw, str) else list(raw or []) if isinstance(raw, (list, tuple)) else []
    ms = [m for m in ms if isinstance(m, str) and m in METHOD_KEYS]
    if not ms:
        return ""
    ft_raw = ck.get("file_targets")
    ft = str(ft_raw.get(game_name, "") if isinstance(ft_raw, dict) else "").strip()
    g = game_config(game_name, cfg)
    kw = g.target if g else ""
    for r in get_rules(cfg):
        if (r["methods"] == ms and (r.get("file_target") or "") == ft
                and (not r.get("keyword") or r["keyword"] == kw)):
            return r["id"]
    return ""


def rule_id_for(cfg: dict, game_name: str) -> str:
    """该游戏引用的规则 id；空字符串表示「没绑定，沿用默认判断方式」。

    优先级：界面里显式绑定（选默认规则也算） > 默认规则（规则库里标的，
    所有没显式绑定的游戏都用它） > 旧版单游戏方式（能对上规则就认） > 内置默认规则。
    显式绑过但规则被删掉的悬空 id，认作「未设定」跟默认规则走。"""
    ck = cfg.get("check") or {}
    stored = ck.get("rule_map")
    if isinstance(stored, dict) and game_name in stored:
        rid = str(stored.get(game_name) or "")
        if rid and get_rule(cfg, rid):
            return rid
        # 显式未绑定 / 悬空 id → 不在这里返回，跟默认规则走
    dr = get_default_rule(cfg)
    if dr:
        return dr
    legacy = _legacy_rule_id(cfg, game_name)
    if legacy:
        return legacy
    methods_all = ck.get("methods")
    if isinstance(methods_all, dict) and game_name in methods_all:
        return ""                       # 旧配置里的自定义方式，交给 rule_of 合成
    return DEFAULT_RULE_MAP.get(game_name, "")


def rule_usage(cfg: dict, rule_id: str) -> List[str]:
    """哪些游戏在用这条规则（按当前解析结果算）。"""
    return [g.name for g in all_games(cfg)
            if rule_id and rule_id_for(cfg, g.name) == rule_id]


def get_default_rule(cfg: dict) -> str:
    """规则库里标了「默认规则」的那条 id（不存在 / 被删了则返回空）。"""
    ck = cfg.get("check") or {}
    rid = str(ck.get("default_rule") or "")
    return rid if rid and get_rule(cfg, rid) else ""


def set_default_rule(cfg: dict, rid: str) -> None:
    """设置 / 取消默认规则；再传一次同 id 即取消。"""
    ck = cfg.setdefault("check", {})
    rid = str(rid or "")
    if rid and rid != ck.get("default_rule") and get_rule(cfg, rid):
        ck["default_rule"] = rid
    else:
        ck.pop("default_rule", None)


def is_game_bound(cfg: dict, game_name: str) -> bool:
    """游戏是否显式设置过规则（下拉里选过一条，选默认规则也算；区别于「未设定」）。"""
    rm = (cfg.get("check") or {}).get("rule_map")
    rid = str((rm.get(game_name) if isinstance(rm, dict) else "") or "")
    return bool(rid) and bool(get_rule(cfg, rid))


def rule_of(cfg: dict, game_name: str) -> dict:
    """该游戏实际生效的规则（可以是规则库里的，也可以是旧配置合成的）。"""
    rid = rule_id_for(cfg, game_name)
    if rid:
        r = get_rule(cfg, rid)
        if r:
            return r
    g = game_config(game_name, cfg)
    ck = cfg.get("check") or {}
    methods_all = ck.get("methods")
    methods = (methods_all.get(game_name) if isinstance(methods_all, dict) else None) \
        or get_default_methods(cfg)
    if isinstance(methods, str):
        methods = [methods]
    if not isinstance(methods, (list, tuple)):
        methods = []
    ft_all = ck.get("file_targets")
    ft = str(ft_all.get(game_name, "") if isinstance(ft_all, dict) else "").strip()
    return {"id": "", "name": "旧版自定义（未绑定规则）",
            "methods": canonical_methods(
                [m for m in methods if isinstance(m, str) and m in METHOD_KEYS]),
            "keyword": g.target if g else "", "file_target": ft,
            "ext": (g.extension if g else "") or "",
            "note": "旧配置里的单游戏判断方式；在界面里绑一条规则即可统一管理"}


def rule_ext(rule: dict, game: Optional[GameConfig]) -> Optional[str]:
    """扩展名优先取规则库的「扫描文件后缀」，规则留空时回退游戏自带的后缀。

    空 = 不过滤，扫描所有文件。内置规则的 ext 一律为空（它们靠日志关键字判断），
    若不回退到 game.extension，扫描就会在自动化程序根目录下把所有文件
    （exe / dll / 图片 / 配置）逐个整读一遍，既慢又容易在备份文件里误命中关键字。

    H5（v1.7.32）：规则与游戏后缀**双双为空**时（自定义游戏没填 ext、规则也没填），
    回退 ".log" —— 本程序检查的是自动化程序日志，不该整读程序根目录下所有文件；
    内置游戏 extension 本就是 ".log"，此回退不影响它们。用户想扫其它后缀（如 .txt）
    可在规则里显式填写。"""
    ext = str((rule or {}).get("ext") or "").strip()
    if ext:
        return ext
    gext = str(getattr(game, "extension", "") or "").strip()
    if gext:
        return gext
    return ".log"


def parse_exts(ext: Optional[str]) -> Optional[List[str]]:
    """把规则里的「扩展名」字段（逗号 / 空格 / 分号分隔，可带点）解析成小写后缀列表。

    空字符串 / None 表示「不过滤，扫描所有文件」。例如 ".log, .txt" → [".log", ".txt"]。
    短后缀会自动补点（"log" → ".log"）。"""
    if not ext or not str(ext).strip():
        return None
    out: List[str] = []
    for part in re.split(r"[,\s;]+", str(ext).strip()):
        part = part.strip().lower()
        if not part:
            continue
        if not part.startswith("."):
            part = "." + part
        if part not in out:
            out.append(part)
    return out or None


def rule_keyword(rule: dict, game: Optional[GameConfig] = None) -> str:
    kw = str((rule or {}).get("keyword") or "").strip()
    return kw or (game.target if game else "")


def describe_rule(keyword: str, folder: str, ext: Optional[str],
                  methods: List[str], file_target: str = "",
                  with_folder: bool = True) -> str:
    """把判断方式翻译成一句可核对的具体规则：看哪些文件、比什么、以什么为准。

    with_folder=False 时用「自动化程序日志」代替完整路径（界面里一行放得下）。
    不再拼「只查哪些日志文件夹、不递归子目录」的尾巴：那是「日志文件夹判定」
    开关的职责，在该设置行说明一次即可，不重复进每条规则描述。"""
    exts = parse_exts(ext)
    ext_txt = (" " + "、".join(f"*{e}" for e in exts) + " ") if exts else "文件"
    if with_folder:
        where, lead = f"{folder} 下", "读 "
    else:
        where, lead = "自动化程序日志下", "读"
    kw = f"「{keyword}」" if keyword else "完成关键字"
    out = []
    for raw_m in methods:
        m = canonical_method(raw_m)
        if m == "keyword":
            out.append(f"{lead}{where}今天修改过的{ext_txt}的全文，出现{kw}即算完成")
        elif m == "log_today":
            out.append(f"{where}只要有一个今天修改过的{ext_txt}就算完成（不读内容）")
        elif m == "file_exists":
            out.append(f"{where}「{file_target or '未设置文件名'}」存在且今天修改过才算完成")
    return "；或 ".join(out)


def rule_text(cfg: dict, game: GameConfig, rule: Optional[dict] = None,
              with_folder: bool = True) -> str:
    """把「规则 + 自动化程序目录」翻译成一句可核对的话。"""
    r = rule or rule_of(cfg, game.name)
    if rule_is_advanced(r):
        # 高级规则自带目录：直接把目录写进句子里，别再提「日志文件夹判定」那套默认目录
        dirs = rule_scan_folders(r, program_dir_of(game.folder, cfg))
        if dirs:
            where = "、".join(dirs) if with_folder else "规则指定的日志文件夹"
            return describe_rule(rule_keyword(r, game), where, rule_ext(r, game),
                                 r.get("methods") or [DEFAULT_METHOD],
                                 r.get("file_target", ""), True)
    return describe_rule(rule_keyword(r, game), game.folder, rule_ext(r, game),
                         r.get("methods") or [DEFAULT_METHOD],
                         r.get("file_target", ""), with_folder)


def rule_name_of(cfg: dict, game_name: str) -> str:
    """该游戏引用的规则名（没绑规则时给出明确说明）。"""
    rid = rule_id_for(cfg, game_name)
    r = get_rule(cfg, rid) if rid else None
    return r["name"] if r else "未绑定（沿用默认判断方式）"


def describe_failure(keyword: str, ext: Optional[str], methods: List[str],
                     file_target: str, scanned: int, folder_exists: bool) -> str:
    """未完成时的一句话原因：比了什么关键字、读了几个什么文件。"""
    exts = parse_exts(ext)
    ext_txt = "、".join(f"*{e}" for e in exts) if exts else "文件"
    ms = canonical_methods(methods)
    kw = keyword if "keyword" in ms else ""
    ft = file_target if any(m in ("file_exists", "file_today") for m in methods) else ""
    parts = []
    if kw:
        parts.append(f"未命中「{kw}」")
    if ft:
        parts.append(f"「{ft}」今天未生成")
    if not parts:
        if "log_today" in ms:
            return f"今天还没有新的 {ext_txt}"
        parts.append("未满足判断方式")
    head = " 或 ".join(parts)
    if not folder_exists:
        return f"{head} · 自动化程序日志文件夹不存在"
    if ft and not kw:
        return head                     # 文件方式只比文件，不用报扫描数
    if scanned:
        return f"{head} · 扫了 {scanned} 个今天的 {ext_txt}"
    return f"{head} · 今天没有可读的 {ext_txt}（旧日志不算）"


# 排序方式：常规排序与特殊排序分两类；特殊排序选「不启用」时用常规排序
SORT_MODES_BASIC = [
    ("default", "默认顺序"),
    ("name", "按名称 A-Z"),
    ("streak", "无错天数"),
    ("logsize", "日志大小"),
]
SORT_MODES_SPECIAL = [
    ("none", "不启用"),
    ("failed_first", "未完成优先"),
    ("error_first", "异常优先"),
    ("manual", "手动拖拽"),
]
DEFAULT_SORT_SPECIAL = "failed_first"
# 兼容旧调用：全部排序键合集
DEFAULT_SORT = "default"

# 「程序检查规则」页的排序：常见排序复用 sort_items；另有「未配置优先」开关（默认开）
GAME_RULE_SORTS = [
    ("default", "默认顺序"),
    ("name", "按名称 A-Z"),
    ("streak", "无错天数"),
    ("logsize", "日志大小"),
    ("failed_first", "未完成优先"),
    ("error_first", "异常优先"),
]
DEFAULT_GAME_RULE_SORT = "default"


def get_game_rules_sort(cfg: dict) -> str:
    m = (cfg.get("check") or {}).get("rules_sort", DEFAULT_GAME_RULE_SORT)
    return m if m in dict(GAME_RULE_SORTS) else DEFAULT_GAME_RULE_SORT


def game_rules_unbound_first(cfg: dict) -> bool:
    return bool((cfg.get("check") or {}).get("rules_unbound_first", True))


# ==================== 游戏条目 ====================

@dataclass
class Game:
    key: str
    name: str
    folder: str
    target: str
    extension: Optional[str]
    success_message: str
    program_dir: str = ""
    program_exists: bool = True       # 自动化程序目录当前是否存在（不存在 → 页面上标红）
    is_maawork: bool = False
    # 检查结果
    daily: str = "unknown"            # done | failed | unknown
    detail: str = ""                  # 扫描说明 / 错误信息
    files_scanned: int = 0
    rule: str = ""                    # 当前判断方式的完整规则说明（工具提示用）
    log_size: int = 0                 # debug 目录顶层 .log 合计字节
    threshold_mb: int = DEFAULT_LOG_THRESHOLD_MB
    suspicious: bool = False
    error_flags: Set[str] = field(default_factory=set)   # on_error / screencap
    streak: int = 0                   # 连续无错天数
    state: str = "idle"               # idle | running | done
    scanned: bool = False
    excluded: bool = False            # 用户手动排除，不参与检查
    match_ts: float = 0.0             # v1.10.26：当日日志里命中完成条件的文件修改时间
    # 运行时字段：MainWindow 每次刷新行之前用它算好「考虑手动覆盖后的未完成」，
    # 让游戏列表行的徽章/边框和总览统计、筛选、托盘角标保持同一口径。
    eff_failed: Optional[bool] = None

    @property
    def has_error(self) -> bool:
        return bool(self.error_flags)

    @property
    def debug_dir(self) -> str:
        return os.path.join(self.program_dir, DEBUG_FOLDER_NAME) if self.program_dir else ""


# ==================== 配置与路径 ====================

def app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


_CONFIG_DIR_CACHE = ""


def config_dir() -> str:
    """配置/数据目录：exe 同目录可写就用旁边，否则回落到 %APPDATA%\\DailyChecker。

    程序放进 Program Files、只读盘、网络盘，或 exe 所在 U 盘已拔出时，exe 目录写不
    进去——以前 save_config 会直接抛 OSError，用户的设置改动、检查记录静默丢失。
    这里先探测可写性再决定位置，结果缓存（目录不会频繁变，避免每次调用都写探针）。
    """
    global _CONFIG_DIR_CACHE
    if _CONFIG_DIR_CACHE:
        return _CONFIG_DIR_CACHE
    fallback = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "DailyChecker")
    for cand in (app_dir(), fallback):
        # 探针文件必须每个进程一个名字：测试 / 截图脚本独立进程 import core 与
        # 常驻 GUI 几乎同时探测时，共用一个 ".write_test" 会互相删除 —— 后到者
        # os.remove 抛 FileNotFoundError，被判成「目录不可写」而回落到 %APPDATA%，
        # 结果两个进程指着两份不同的 config.json，改配置一边不生效。
        probe = os.path.join(cand, ".write_test_%d_%s"
                             % (os.getpid(), os.urandom(3).hex()))
        try:
            os.makedirs(cand, exist_ok=True)
            with open(probe, "w") as f:
                f.write("1")
        except Exception:
            continue
        try:
            os.remove(probe)
        except OSError:
            pass            # 删不掉不代表写不进去，留着也无害
        _CONFIG_DIR_CACHE = cand
        return cand
    # 都不可写：退回 exe 目录，让写盘失败照常暴露（上层记录 crash.log）
    _CONFIG_DIR_CACHE = app_dir()
    return _CONFIG_DIR_CACHE


def default_cache_root() -> str:
    """检测数据目录默认 = 程序根目录；根目录不可写时跟随 config_dir() 落 APPDATA。"""
    return config_dir()


LEGACY_CACHE_ROOT = r"D:\Automate\Cache"      # 旧版默认位置（迁移用）


def migrate_cache_state(cfg: dict) -> bool:
    r"""老版本默认把状态放在 D:\Automate\Cache；改为程序根目录后把状态文件搬过来，
    保住无错天数连续。只在「没手动设置过目录 + 新位置没文件 + 旧位置有文件」时搬。"""
    if str((cfg.get("check") or {}).get("cache_dir") or "").strip():
        return False
    new_root = default_cache_root()
    old_state = os.path.join(LEGACY_CACHE_ROOT, "error_detect_state.json")
    new_state = os.path.join(new_root, "error_detect_state.json")
    if not os.path.isfile(old_state) or os.path.isfile(new_state):
        return False
    try:
        os.makedirs(new_root, exist_ok=True)
        shutil.copy2(old_state, new_state)
        return True
    except Exception:
        return False


def cache_dir() -> str:
    # 必须经 config_dir()：测试 / 截图脚本把它指到临时目录来隔离配置，
    # 以前这里直接写 app_dir()，导致「隔离」实际仍在写真实配置（审计点一遍
    # 所有按钮 = 真把程序移除、开关翻面）。config_dir() 默认就是 app_dir()，
    # 正常运行时行为不变。
    return os.path.join(config_dir(), "config")


def config_path() -> str:
    return os.path.join(cache_dir(), "config.json")


_RUNTIME_KEEP_DAYS = 7        # 运行期日志/残留文件统一保留 7 天


def cleanup_runtime(keep_days: int = _RUNTIME_KEEP_DAYS) -> int:
    """清理运行期累积的日志与残留文件，返回清理的文件数。

    覆盖：crash.log* 轮转（当前 crash.log 每天都可能追加，mtime 保持新鲜，
    超 7 天没再写过说明程序长期没跑，轮转出的 .1/.2 可以清）、配置目录下的
    *.tmp 残留（原子写崩溃留下的半截文件）。
    只删「超过 keep_days 天没再写过」的**垃圾文件**；绝不碰活跃状态文件：
    error_detect_state.json（无错天数）、notify_state.json（推送记录）、
    规则库/清单等用户数据——它们可能几天不被写，删了就是永久丢失。
    """
    removed = 0
    base = config_dir()
    # crash.log 当前文件永不删（保留最近崩溃现场）；只清轮转出的 .1/.2/.3
    for n in ("crash.log.1", "crash.log.2", "crash.log.3"):
        p = os.path.join(base, n)
        try:
            if os.path.isfile(p) and (time.time() - os.path.getmtime(p)) > keep_days * 86400:
                os.remove(p)
                removed += 1
        except OSError:
            pass
    # 配置目录下的 *.tmp 残留（原子写崩溃留下的半截文件）
    for d in (cache_dir(), base):
        try:
            entries = os.listdir(d)
        except OSError:
            continue
        for n in entries:
            if not n.endswith(".tmp"):
                continue
            p = os.path.join(d, n)
            try:
                if os.path.isfile(p) and (time.time() - os.path.getmtime(p)) > keep_days * 86400:
                    os.remove(p)
                    removed += 1
            except OSError:
                pass
    return removed


def open_in_explorer(path: str) -> None:
    try:
        if os.path.isdir(path):
            subprocess.Popen(["explorer", os.path.normpath(path)])
        elif os.path.isfile(path):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
    except Exception:
        pass




def load_config() -> dict:
    cfg = {
        "ui": {"preset": "acrylic", "theme": "auto", "blur": True},
        "background": {"close_to_tray": True, "check_enabled": False,
                       "interval_min": 720, "auto_notify": True},
        "dingtalk": dict(DEFAULT_DING),
        "check": {"threshold_mb": DEFAULT_LOG_THRESHOLD_MB,
                  "thresholds": dict(DEFAULT_GAME_THRESHOLDS),
                  "cache_dir": "",
                  "excluded": [],
                  "methods": {},
                  "rules": None,           # None = 用内置规则库
                  "rule_map": {},
                  "custom_games": [],
                  "default_method": DEFAULT_METHOD,
                  "error_check": True,
                  # 异常提示范围：all=全部提示 / today=仅当天执行产生的（v1.10.33）
                  "error_alert_scope": DEFAULT_ERROR_ALERT_SCOPE,
                  # 按游戏单独开关 onerror 检查：游戏名 → 是否检查（缺省 = 检查）。
                  # 与总开关 error_check 是「与」关系：任一关掉就不扫该游戏。
                  "error_check_map": {},
                  "log_threshold_check": True,   # 是否启用日志体积阈值（存疑）检查
                  "streak_check": True,          # 是否统计 / 展示无错天数
                  "log_folder_check": True,      # 是否启用根目录日志文件夹判定
                  # 某款游戏的「自动化程序目录」不存在（程序被删 / 目录改名）时，
                  # 直接从检查清单移除（记录在 removed_games，可恢复）；盘符没挂上 /
                  # 扫描根目录打不开时不删（环境问题，见 missing_program_guard）。
                  # 关掉则只标红保留、本轮跳过不判失败。
                  "prune_missing_program": True,
                  # 用户手动从程序检查规则页移除的程序（含内置）。移除的内置程序记在这里，
                  # 不会被「自动更新扫描文件夹下的程序」重新加回来。
                  "removed_games": [],
                  "log_folders": list(DEFAULT_LOG_FOLDERS),
                  "fixed_marks": {},             # 关注列表里手动标记「已修复」的游戏
                  "manual_states": {},           # 总览右键手动设的已完成/未完成，下一轮检查自动清空
                  "summary_sort": DEFAULT_SUMMARY_SORT,
                  "folder_map": {},
                  "folder_map_removed": [],
                  "file_targets": {},
                  "sort_mode": DEFAULT_SORT,
                  "sort_special": DEFAULT_SORT_SPECIAL,
                  "manual_order": []},
    }
    try:
        with open(config_path(), "r", encoding="utf-8") as f:
            stored = json.load(f)
        stored_ck = stored.get("check") if isinstance(stored.get("check"), dict) else {}
        for k, v in stored.items():
            if k in cfg and isinstance(cfg[k], dict) and isinstance(v, dict):
                cfg[k].update(v)
            elif k in cfg and isinstance(cfg[k], dict) and not isinstance(v, dict):
                # 配置里把对象键写成 null / 数组 / 字符串（手改坏、旧版导出、编辑器
                # 误操作）时，原样合入会让后面所有 .get() 抛 AttributeError 白屏。
                # 保留整组默认值，用户其它正确设置不受影响。
                continue
            else:
                cfg[k] = v
        # v1.7.18 迁移必须看「磁盘上写了什么」：默认值里已经有新键，合并后再判断
        # 会把老配置里明确关掉的 False 覆盖成默认 True —— 那等于替用户决定自动删程序。
        if "prune_missing_program" not in stored_ck:
            for legacy in ("fail_on_missing_program", "fail_on_missing_root"):
                if legacy in stored_ck:
                    cfg["check"]["prune_missing_program"] = bool(stored_ck.get(legacy))
                    break
    except FileNotFoundError:
        pass
    except Exception:
        # 配置文件损坏时先留一份备份，别让下一次保存直接把原内容抹掉
        try:
            import shutil
            shutil.copy2(config_path(), config_path() + ".corrupt")
        except Exception:
            pass
    _migrate_merge_m9a(cfg)
    _migrate_rule_advanced(cfg)
    _migrate_missing_program(cfg)
    migrate_notify_v11031(cfg)
    _sanitize_check_cfg(cfg)
    return cfg


_CHECK_DICT_FIELDS = ("thresholds", "methods", "rule_map", "error_check_map",
                      "fixed_marks", "manual_states", "folder_map", "file_targets",
                      # removed_games 一直是 dict（名称 → 目录/完整信息）；曾误放
                      # 在列表类字段里，重启后整张移除记录被清洗掉、程序悄悄复活。
                      "removed_games")
_CHECK_LIST_FIELDS = ("excluded", "custom_games", "log_folders",
                      "folder_map_removed", "manual_order", "target_folders",
                      "scan_dirs", "default_methods")


def _sanitize_check_cfg(cfg: dict) -> None:
    """把 check 里类型写坏的子项摘掉/规整，让后续 getter 不必到处判类型。

    场景：手改 config.json、旧版本/同步工具写坏、把数组写成对象等。
    顶层 check 已是 dict（load_config 合并时保证），但 thresholds / methods /
    rule_map / folder_map 等嵌套字段若被写成标量，getter 里 `.get()` / `.items()`
    会抛 AttributeError，表现为启动白屏或整轮检查直接 fatal。
    这里的策略是「保留默认行为」：类型不对的键直接丢弃（缺省即回退默认），
    能规整成安全值的做最小清洗，不动合法的用户数据。
    """
    if not isinstance(cfg, dict):
        return
    ck = cfg.get("check")
    if not isinstance(ck, dict):
        return
    for k in _CHECK_DICT_FIELDS:
        if k in ck and not isinstance(ck[k], dict):
            ck.pop(k, None)
    for k in _CHECK_LIST_FIELDS:
        if k in ck and not isinstance(ck[k], (list, tuple)):
            ck.pop(k, None)
    if "rules" in ck and ck["rules"] is not None and not isinstance(ck["rules"], list):
        ck.pop("rules", None)
    # 列表内的脏元素：只留本项期望的类型，避免下游迭代/解包时崩
    if isinstance(ck.get("excluded"), (list, tuple)):
        ck["excluded"] = [str(x) for x in ck["excluded"] if isinstance(x, (str, int, float))]
    if isinstance(ck.get("custom_games"), list):
        ck["custom_games"] = [d for d in ck["custom_games"] if isinstance(d, dict)]
    if isinstance(ck.get("log_folders"), (list, tuple)):
        ck["log_folders"] = [str(x) for x in ck["log_folders"]
                             if isinstance(x, (str, int, float))]
    # rule_map 的值必须是规则 id 字符串；写成对象/数组时不能当规则用，丢弃该条
    if isinstance(ck.get("rule_map"), dict):
        ck["rule_map"] = {str(k): v for k, v in ck["rule_map"].items()
                          if isinstance(v, str) and v.strip()}
    # methods 的值可以是字符串或字符串列表；其它类型丢弃该条
    if isinstance(ck.get("methods"), dict):
        clean_m = {}
        for k, v in ck["methods"].items():
            if isinstance(v, str):
                clean_m[str(k)] = v
            elif isinstance(v, (list, tuple)):
                ms = [str(x) for x in v if isinstance(x, str)]
                if ms:
                    clean_m[str(k)] = ms
        ck["methods"] = clean_m
    # 文本型枚举：非字符串回退默认（getter 也会兜底，这里让写盘内容干净）
    for k in ("default_method", "sort_mode", "sort_special", "summary_sort", "cache_dir"):
        if k in ck and not isinstance(ck[k], str):
            ck.pop(k, None)


def _migrate_missing_program(cfg: dict) -> None:
    """程序目录不存在时的处理：判失败 → 自动移除（v1.7.18）。

    v1.7.15 用过 fail_on_missing_root（扫描根目录全缺 → 整轮判失败），v1.7.16
    改成逐程序的 fail_on_missing_program，两者都只是让这一款每轮报红。v1.7.18
    改成「自动移除」：老配置里开着这个行为（True 或缺省）的，升级后就是自动
    移除；明确关掉过的保持关着，由用户自己决定什么时候清清单。
    """
    ck = cfg.get("check")
    if not isinstance(ck, dict):
        return
    if "prune_missing_program" not in ck:
        legacy = ck.get("fail_on_missing_program",
                        ck.get("fail_on_missing_root", True))
        ck["prune_missing_program"] = bool(legacy)
    ck.pop("fail_on_missing_program", None)
    ck.pop("fail_on_missing_root", None)


def _migrate_merge_m9a(cfg: dict) -> None:
    """v1.7.3：r_m9a（1999 · 任务已全部完成）并入 r_maa（通用 · 任务已全部完成）。

    只对已落库的自定义规则生效；用内置规则库的配置自动跟随新内置。
    r_maa 的关键词去掉感叹号（子串匹配，有无「！」都命中），否则 1999 的日志
    （没有感叹号）永远匹配不上。"""
    ck = cfg.get("check")
    if not isinstance(ck, dict):
        return
    rules = ck.get("rules")
    if isinstance(rules, list):
        changed = False
        out = []
        for r in rules:
            if not isinstance(r, dict):
                out.append(r)
                continue
            rid = str(r.get("id") or "").strip()
            if rid == "r_m9a":
                changed = True
                continue                      # r_m9a 移除，引用走 rule_map 迁移
            if rid == "r_maa" and str(r.get("keyword") or "") == "任务已全部完成！":
                r = dict(r)
                r["keyword"] = "任务已全部完成"
                r["name"] = "通用 · 任务已全部完成"
                r["note"] = "M9A / MAA / MFAA 系列脚本通用的完成日志（有无感叹号都命中）"
                changed = True
            out.append(r)
        if changed:
            ck["rules"] = out
    rule_map = ck.get("rule_map")
    if isinstance(rule_map, dict):
        for k, v in list(rule_map.items()):
            if v == "r_m9a":
                rule_map[k] = "r_maa"


def _migrate_rule_advanced(cfg: dict) -> None:
    """v1.7.15：星铁改成「高级规则」，日志目录改为 March7thAssistant\\userdata\\logs。

    只处理已落库的 r_hsr：补 advanced / scan_folder，不碰用户自己填的关键字
    （老内置值「每日实训奖励完成」实际匹配不到日志，一并纠正成「每日实训已完成」）。
    用户之后手动关掉高级规则不会被这条迁移再打开 —— 字段已存在即跳过。"""
    ck = cfg.get("check")
    if not isinstance(ck, dict):
        return
    rules = ck.get("rules")
    if not isinstance(rules, list):
        return
    changed = False
    for r in rules:
        if not isinstance(r, dict):
            continue
        if str(r.get("id") or "").strip() != "r_hsr":
            continue
        if str(r.get("keyword") or "").strip() == "每日实训奖励完成":
            r["keyword"] = "每日实训已完成"
            changed = True
        if "advanced" not in r and "scan_folder" not in r:
            r["advanced"] = True
            r["scan_folder"] = r"userdata\logs"
            changed = True
    if changed:
        ck["rules"] = rules


_CFG_LOCK = threading.RLock()


def save_config(cfg: dict) -> None:
    """原子写配置：临时文件 + os.replace，避免写一半崩溃留下截断 JSON 导致下次启动配置丢失。

    检查线程（写手动状态/无错天数）和 UI 线程（改开关/规则）都会调用，共用一个
    临时文件名会互相截断：一边 json.dump 到一半被另一边清空，os.replace 还可能
    撞上文件占用。加锁 + 按 pid 命名临时文件，两个进程同时写也不会互相破坏。
    """
    with _CFG_LOCK:
        os.makedirs(cache_dir(), exist_ok=True)
        p = config_path()
        tmp = "%s.%d.tmp" % (p, os.getpid())
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
        except Exception:
            # 写盘失败（磁盘满 / 并发迭代异常 / 权限）：清掉残留临时文件再抛出，
            # 别让一堆 *.tmp 长期躺在配置目录里（下次启动被当成脏数据）
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass
            raise


# ==================== 每日推送状态 ====================
# 「每天只自动推送一次」需要知道今天推过没有。单独存一个小文件，而不是塞进
# config.json：config 会被界面线程和检查线程整份改写，推送状态混在里面容易被
# 旧快照覆盖；独立文件只管一件事，坏了删掉就恢复默认（当作今天没推过）。

NOTIFY_STATE_NAME = "notify_state.json"
_NOTIFY_LOCK = threading.RLock()

# 推送来源：界面上要能说清「今天这条是谁发的」（标签用短词，塞得进胶囊）
NOTIFY_SOURCE_LABEL = {
    "auto": "自动",
    "manual": "手动",
    "cli": "命令行",
}


def data_root(cfg: dict) -> str:
    """检测数据目录（与 error_detect_state.json 同处）。"""
    d = str((cfg.get("check") or {}).get("cache_dir") or "").strip()
    return os.path.normpath(d) if d else default_cache_root()


def notify_state_path(cfg: dict) -> str:
    return os.path.join(data_root(cfg), NOTIFY_STATE_NAME)


def load_notify_state(cfg: dict) -> dict:
    default = {"last_date": "", "last_time": "", "last_source": "", "last_count": 0}
    try:
        with open(notify_state_path(cfg), "r", encoding="utf-8") as f:
            st = json.load(f)
        if not isinstance(st, dict):
            raise ValueError("notify_state.json 顶层不是对象")
        for k, v in default.items():
            st.setdefault(k, v)
        return st
    except Exception:
        # 文件不存在 / 写坏 / 无权限：都当作「今天没推过」，宁可多推一次，
        # 也别因为一个坏文件把当天的通知彻底吞掉。
        # H9（v1.7.32）：文件**存在但损坏**时，先把坏文件备份成 .corrupt
        # 再回默认。这样「坏文件 → 今天没推过 → 多推一次」只发生一次：
        # 下次 mark_notified 成功写盘会原子替换掉坏文件，不会反复多推；
        # .corrupt 也保留原始内容供排查（与 error_detect_state 的做法一致）。
        path = notify_state_path(cfg)
        try:
            if os.path.isfile(path):
                import shutil
                shutil.copy2(path, path + ".corrupt")
        except Exception:
            pass
        return dict(default)


def today_str() -> str:
    return time.strftime("%Y-%m-%d")


def notified_today(cfg: dict) -> bool:
    return load_notify_state(cfg).get("last_date") == today_str()


def mark_notified(cfg: dict, source: str = "manual", count: int = 0) -> dict:
    """记录「今天已经推送过一次」。任何成功推送都要调用（自动 / 手动 / 命令行）。"""
    st = {
        "last_date": today_str(),
        "last_time": time.strftime("%H:%M"),
        "last_source": str(source or "manual"),
        "last_count": int(count or 0),
    }
    with _NOTIFY_LOCK:
        try:
            os.makedirs(data_root(cfg), exist_ok=True)
            p = notify_state_path(cfg)
            tmp = "%s.%d.tmp" % (p, os.getpid())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(st, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
        except Exception:
            # 状态写不进去不能影响「通知已经发出去」这个事实；只是明天可能多推一次
            pass
    return st


def notify_today_text(cfg: dict) -> str:
    """界面用的一句话：今天推过就返回「今日 09:12 已推送」，否则空串。"""
    st = load_notify_state(cfg)
    if st.get("last_date") != today_str():
        return ""
    t = str(st.get("last_time") or "")
    src = NOTIFY_SOURCE_LABEL.get(str(st.get("last_source") or ""), "")
    return (f"今日 {t} 已推送" if t else "今日已推送") + (f"（{src}）" if src else "")


def plan_notify(*, cli_mode: bool, cli_notify: bool, auto: bool,
                cancelled: bool, channels, already_today: bool,
                auto_mode: Optional[str] = None) -> Tuple[bool, str]:
    """这一轮检查结束后要不要推送、来源标记是什么。

    规则（与设置页文案一致，v1.10.31 三档额外通知）：
    - 没有开启任何通知方式 → 不发（否则界面会说「正在推送」却什么都没发）
    - 检查被中途停止 → 不发
    - 命令行显式 --notify → 发，且不受「今天已推送」限制（用户明确要求）
    - 自动推送档位 off → 不发；always → 每次检查都发（忽略今日已推）；
      daily_first → 今天还没推过才发
    - auto_mode 省略时按旧 auto 布尔值推导（daily_first / off），兼容旧调用
    返回 (是否发送, 来源)；来源用于记录「今天这条是谁发的」。
    """
    source = "cli" if cli_mode else "auto"
    # cancelled 优先于 cli 显式 --notify：检查被停止时整轮结果不可信，
    # 哪怕是命令行触发也不该把半截结果推给用户（顺带避免触发进程死等回执）。
    if cancelled or not channels:
        return False, source
    if cli_mode:
        return bool(cli_notify), "cli"
    mode = auto_mode if auto_mode in AUTO_NOTIFY_MODE_KEYS else (
        "daily_first" if auto else "off")
    if mode == "off":
        return False, "auto"
    if mode == "always":
        return True, "auto"
    return (not already_today), "auto"


def rule_text_bare(rule: dict) -> str:
    """规则库列表里的一句话说明（不涉及具体游戏的目录）。"""
    text = describe_rule(rule.get("keyword", ""), "", rule.get("ext") or None,
                         rule.get("methods") or [DEFAULT_METHOD],
                         rule.get("file_target", ""), with_folder=False)
    dirs = split_rule_folders((rule or {}).get("scan_folder"))
    if rule_is_advanced(rule) and dirs:
        text = "只在规则指定的目录里找（" + "、".join(dirs) + "）；" + text
    return text


def set_game_rule(cfg: dict, game_name: str, rule_id: str) -> None:
    """把游戏显式绑定到某条规则（选默认规则也算，绑定后不再置顶）；

    rule_id 为空表示回到「未设定」：从 rule_map 里删掉，跟随默认规则。"""
    ck = cfg.setdefault("check", {})
    rm = dict(ck.get("rule_map") or {})
    rid = str(rule_id or "")
    if rid:
        rm[game_name] = rid
    else:
        rm.pop(game_name, None)     # 未设定：不留在 rule_map 里，程序检查规则页置顶
    if rm:
        ck["rule_map"] = rm
    else:
        ck.pop("rule_map", None)
    # 显式绑定后，旧版的单游戏方式覆盖就不再参与了
    (ck.get("methods") or {}).pop(game_name, None)
    (ck.get("file_targets") or {}).pop(game_name, None)


def add_game(cfg: dict, name: str, folder: str, ext: str = ".log",
             success_message: str = "", rule_id: str = "",
             keyword: str = "") -> bool:
    """添加（或覆盖）一款自定义游戏，并绑定规则。"""
    name = str(name or "").strip()
    folder = str(folder or "").strip()
    if not name or not folder:
        return False
    ck = cfg.setdefault("check", {})
    items = [d for d in (ck.get("custom_games") or []) if isinstance(d, dict)]
    items = [d for d in items if str(d.get("name") or "").strip() != name]
    items.append({"name": name, "folder": folder,
                  "ext": str(ext or "").strip(),
                  "success_message": str(success_message or "").strip(),
                  "keyword": str(keyword or "").strip()})
    ck["custom_games"] = items
    # 手动重新添加 = 用户想把它加回来，清掉「已移除」记号
    removed = _removed_raw(cfg)
    if name in removed:
        removed.pop(name)
        if removed:
            ck["removed_games"] = removed
        else:
            ck.pop("removed_games", None)
    if rule_id:
        set_game_rule(cfg, name, rule_id)
    return True


def rename_game(cfg: dict, old: str, new: str) -> bool:
    """把自定义游戏改名，并把所有「按名字索引」的配置一起迁移。

    以前编辑游戏时改名，实际是用新名字又 add 了一次：旧条目留在 custom_games 里，
    列表里新旧两条、旧的那条还在被检查，用户以为改名没生效。
    """
    old = str(old or "").strip()
    new = str(new or "").strip()
    if not old or not new:
        return False
    if old == new:
        return True
    if any(g.name == old for g in DAILY_GAMES):
        return False                    # 内置游戏不能改名
    ck = cfg.setdefault("check", {})
    items = [d for d in (ck.get("custom_games") or []) if isinstance(d, dict)]
    hit = False
    for d in items:
        if str(d.get("name") or "").strip() == old:
            d["name"] = new
            hit = True
    if not hit:
        return False
    for key in ("rule_map", "methods", "file_targets", "thresholds",
                "threshold_enabled", "error_check_map", "folder_map"):
        m = ck.get(key)
        if isinstance(m, dict) and old in m:
            m[new] = m.pop(old)
    for key in ("fixed_marks", "manual_states"):
        m = ck.get(key)
        if isinstance(m, dict) and old in m:
            m[new] = m.pop(old)
    ck["excluded"] = [new if x == old else x for x in (ck.get("excluded") or [])]
    ck["manual_order"] = [new if x == old else x
                          for x in (ck.get("manual_order") or [])]
    return True


def _removed_raw(cfg: dict) -> Dict[str, dict]:
    """check.removed_games 的规范化读取：程序名 → 完整信息（至少含 folder）。

    v1.7.29 之前只存「名称 → 目录」字符串，恢复自定义程序时成功关键字 / 后缀 /
    完成文案都会丢。现在存完整信息（folder / keyword / ext / success_message），
    恢复时能原样还原；旧字符串 / 列表形态照常兼容（当成目录、无其它字段）。
    """
    raw = (cfg.get("check") or {}).get("removed_games")
    if isinstance(raw, dict):
        out: Dict[str, dict] = {}
        for k, v in raw.items():
            name = str(k).strip()
            if not name:
                continue
            if isinstance(v, dict):
                info = {kk: str(vv or "") for kk, vv in v.items()
                        if kk in ("folder", "keyword", "ext", "success_message")}
            else:
                info = {"folder": str(v or "")}
            out[name] = info
        return out
    if isinstance(raw, list):
        return {str(x).strip(): {"folder": ""} for x in raw if str(x).strip()}
    return {}


def get_removed_games(cfg: dict) -> List[str]:
    """被手动移除的程序名（保持写入顺序）。"""
    return list(_removed_raw(cfg))


def remove_game(cfg: dict, name: str) -> bool:
    """从检查清单里移除一款程序（内置的也能移除）。

    移除记录连目录一起写进 check.removed_games：
      · 内置程序不能删清单定义，靠这条记录过滤；
      · 自定义程序虽然从 custom_games 删掉，但目录还在的话「自动更新扫描文件夹」
        下一轮又会把它加回来 —— 记下名字就不会复活；
      · 目录一起存着，「恢复已移除」时能原样加回去。
    按名字索引的规则 / 阈值等引用故意保留：恢复后还能接着用。
    """
    name = str(name or "").strip()
    if not name:
        return False
    ck = cfg.setdefault("check", {})
    builtin = any(g.name == name for g in DAILY_GAMES)
    items = [d for d in (ck.get("custom_games") or []) if isinstance(d, dict)]
    hit = [d for d in items if str(d.get("name") or "").strip() == name]
    if not builtin and not hit:
        return False
    folder = ""
    info = {}
    if builtin:
        folder = next((g.folder for g in DAILY_GAMES if g.name == name), "")
        info = {"folder": folder}
    else:
        folder = str(hit[0].get("folder") or "")
        # 连关键字 / 后缀 / 完成文案一起存档：恢复时原样还原，不能只还目录
        info = {k: str(hit[0].get(k) or "") for k in
                ("folder", "keyword", "ext", "success_message")}
        ck["custom_games"] = [d for d in items if d not in hit]
    removed = _removed_raw(cfg)
    removed.setdefault(name, info)
    ck["removed_games"] = removed
    ck["excluded"] = [x for x in (ck.get("excluded") or []) if x != name]
    ck["manual_order"] = [x for x in (ck.get("manual_order") or []) if x != name]
    for key in ("fixed_marks", "manual_states"):
        m = ck.get(key)
        if isinstance(m, dict):
            m.pop(name, None)
    return True


def restore_game(cfg: dict, name: str) -> bool:
    """恢复一款被移除的程序；自定义程序按记下的完整信息重新加回清单。"""
    name = str(name or "").strip()
    removed = _removed_raw(cfg)
    if name not in removed:
        return False
    info = removed.pop(name)
    ck = cfg.setdefault("check", {})
    if removed:
        ck["removed_games"] = removed
    else:
        ck.pop("removed_games", None)
    folder = str(info.get("folder") or "")
    if folder and not any(g.name == name for g in DAILY_GAMES):
        # 用存档里的原配置恢复：关键字 / 后缀 / 完成文案都在，行为与移除前一致
        add_game(cfg, name, folder,
                 ext=str(info.get("ext") or ""),
                 success_message=str(info.get("success_message") or ""),
                 keyword=str(info.get("keyword") or ""))
    return True


def restore_all_games(cfg: dict) -> int:
    """恢复全部被移除的程序，返回恢复数量。"""
    names = get_removed_games(cfg)
    for n in names:
        restore_game(cfg, n)
    return len(names)


def threshold_check_enabled(cfg: dict, game_name: str) -> bool:
    """分项目的日志阈值子开关（check.threshold_enabled 映射；缺省 = 开）。"""
    en = (cfg.get("check") or {}).get("threshold_enabled")
    if not isinstance(en, dict):
        return True
    return bool(en.get(game_name, True))


def set_threshold_enabled(cfg: dict, game_name: str, on: bool) -> None:
    """设置单款游戏的日志阈值子开关；开 = 删掉覆盖（跟随默认开）。"""
    ck = cfg.setdefault("check", {})
    en = dict(ck.get("threshold_enabled") or {})
    if on:
        en.pop(game_name, None)
    else:
        en[game_name] = False
    if en:
        ck["threshold_enabled"] = en
    else:
        ck.pop("threshold_enabled", None)


def get_scan_depth(cfg: dict) -> int:
    """扫描深度（进入根目录下几层找异常文件夹 / 游戏目录；0 = 不限）。"""
    # 与 as_int 同语义：bool / 非法值回退 0（深度 0 = 不限）
    if isinstance((cfg.get("check") or {}).get("scan_depth"), bool):
        return 0
    try:
        d = int((cfg.get("check") or {}).get("scan_depth", 0))
    except Exception:
        d = 0
    return max(0, d)


def set_scan_depth(cfg: dict, depth: int) -> int:
    d = max(0, min(16, int(depth)))
    cfg.setdefault("check", {})["scan_depth"] = d
    return d


def preview_scan(cfg: dict) -> dict:
    """按给定配置做一次只读扫描预览（扫描目录对话框的「扫描预览」按钮）。

    返回 {"games": 会当作游戏目录的一级子目录,
          "errors": {on_error/screencap: [相对路径,…]}}。"""
    folder_map = get_folder_map(cfg)
    excludes = get_scan_excludes(cfg)
    depth = get_scan_depth(cfg)
    targets = set(get_target_folders(cfg))
    games: List[str] = []
    errors: Dict[str, List[str]] = {}
    for root in get_scan_dirs(cfg):
        root = str(root)
        if not os.path.isdir(root):
            continue
        base = len(os.path.normpath(root).split(os.sep))
        try:
            entries = os.listdir(root)
        except Exception:
            continue
        for n in sorted(entries):
            p = os.path.join(root, n)
            if os.path.isdir(p) and folder_keyword_hit(n, folder_map) \
                    and not is_excluded_dir(p, excludes) and n not in games:
                games.append(n)
        if not targets:
            continue
        for dirpath, dirnames, _ in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if not is_excluded_dir(os.path.join(dirpath, d), excludes)]
            if depth and len(os.path.normpath(dirpath).split(os.sep)) - base >= depth:
                dirnames[:] = []          # 到达深度上限，不再下探
            hits = [d for d in dirnames if d in targets]
            if hits:
                rel = os.path.normpath(os.path.relpath(dirpath, root))
                for h in hits:
                    errors.setdefault(h, []).append(os.path.join(rel, h))
    return {"games": games, "errors": errors, "depth": depth}


def _iter_program_dirs(root: str, folder_map: dict, excludes, depth: int):
    """按扫描深度遍历根目录，产出「可能是自动化程序」的文件夹。

    判定与「文件夹部分映射」一致：名字里包含任一关键词；但容器目录
    （My-maawork 这种，子目录里还有命中项的）不算，只取最里面那层。
    """
    base = len(os.path.normpath(root).split(os.sep))
    seen = 0
    for dirpath, dirnames, _ in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if not is_excluded_dir(os.path.join(dirpath, d), excludes)]
        if depth and len(os.path.normpath(dirpath).split(os.sep)) - base >= depth:
            dirnames[:] = []          # 到达深度上限，不再下探
        seen += len(dirnames)
        if seen > 20000:
            return                    # 扫描目录指到整块盘时别把界面卡死
        for d in dirnames:
            p = os.path.join(dirpath, d)
            if not folder_keyword_hit(d, folder_map):
                continue
            if _has_hit_subdir(p, folder_map, excludes):
                continue              # 分组目录，真正的程序在它下面
            yield p


def sync_discovered_programs(cfg: dict) -> List[str]:
    """把扫描目录里新出现的自动化程序自动加进清单（只新增，不删除）。

    - 名字按「文件夹部分映射」解析（映射不到就用文件夹名），规则跟随默认规则；
    - 已在清单里的（名字或目录相同）跳过，不重复添加；
    - 用户从程序检查规则页移除过的程序不会被自动加回来 —— 那是明确的删除意图，
      要恢复请用页面上的「恢复已移除」；
    - 不再扫描目录下 / 被排除的子目录不会被加进来。
    返回新增的程序名（已排序）。
    """
    folder_map = get_folder_map(cfg)
    excludes = get_scan_excludes(cfg)
    depth = get_scan_depth(cfg)
    games = all_games(cfg)
    known_names = {g.name for g in games}
    known_paths = {os.path.normcase(os.path.normpath(g.folder))
                   for g in games if str(g.folder or "").strip()}
    removed = set(get_removed_games(cfg))
    added: List[str] = []
    for root in get_scan_dirs(cfg):
        root = str(root or "").strip()
        if not root or not os.path.isdir(root):
            continue
        for path in _iter_program_dirs(root, folder_map, excludes, depth):
            norm = os.path.normcase(os.path.normpath(path))
            if norm in known_paths:
                continue
            name = resolve_folder_name(os.path.basename(path), folder_map)
            if not name or name in known_names or name in removed:
                continue
            # 新程序不猜关键字 / 后缀：留空即跟随默认规则，日志靠规则库判断
            if add_game(cfg, name, path, ext="", success_message="", rule_id=""):
                known_names.add(name)
                known_paths.add(norm)
                added.append(name)
    return sorted(added, key=str.lower)


def as_int(value, default: int) -> int:
    """把配置里的任意值安全转成 int；类型不对（"abc"/[1]/null/bool）给默认值。

    配置是用户可以直接手改的 JSON，threshold_mb / interval_min 这类数值键
    被写坏后，裸 int() 会在启动构建界面时直接抛 ValueError。bool 也要拦：
    int(True)==1，把 threshold_mb 手写成 true 会被当成 1MB 而不是默认值。
    """
    # bool 是 int 的子类，必须先判：int(True)==1 会绕过 1 的假象
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def get_threshold_mb(cfg: dict, game_name: str) -> int:
    """指定游戏的日志体积阈值（MB）：单游戏覆盖 > 全局默认。"""
    ck = cfg.get("check") or {}
    default = as_int(ck.get("threshold_mb", DEFAULT_LOG_THRESHOLD_MB),
                     DEFAULT_LOG_THRESHOLD_MB)
    overrides = ck.get("thresholds")
    if not isinstance(overrides, dict):
        overrides = {}
    return as_int(overrides.get(game_name, default), default)


def set_threshold_mb(cfg: dict, game_name: str, mb: int) -> None:
    """设置单游戏日志阈值；等于默认值就删掉覆盖（回到跟随默认）。"""
    ck = cfg.setdefault("check", {})
    default = as_int(ck.get("threshold_mb", DEFAULT_LOG_THRESHOLD_MB),
                     DEFAULT_LOG_THRESHOLD_MB)
    raw_thr = ck.get("thresholds")
    thr = dict(raw_thr) if isinstance(raw_thr, dict) else {}
    mb = int(mb)
    if mb == default:
        thr.pop(game_name, None)
    else:
        thr[game_name] = mb
    ck["thresholds"] = thr




def get_methods(cfg: dict, game_name: str) -> List[str]:
    """该游戏生效的判断方式列表（任一满足即算完成），来自它引用的规则。"""
    return list(rule_of(cfg, game_name)["methods"])


def get_file_target(cfg: dict, game_name: str) -> str:
    """file_exists / file_today 方式要检测的文件名（相对自动化程序日志文件夹），来自规则。"""
    return str(rule_of(cfg, game_name)["file_target"]).strip()


def get_sort_mode(cfg: dict) -> str:
    """常规排序（默认顺序 / A-Z / 无错天数 / 日志大小）。"""
    m = str((cfg.get("check") or {}).get("sort_mode", DEFAULT_SORT))
    return m if m in dict((k, t) for k, t in SORT_MODES_BASIC) else DEFAULT_SORT


def get_sort_special(cfg: dict) -> str:
    """特殊排序（未完成优先 / 异常优先 / 手动拖拽），「none」表示不启用。

    默认未完成优先。"""
    s = str((cfg.get("check") or {}).get("sort_special", ""))
    if s in dict((k, t) for k, t in SORT_MODES_SPECIAL):
        return s
    # 旧版本把特殊排序存在 sort_mode 里，迁移过来
    old = str((cfg.get("check") or {}).get("sort_mode", ""))
    return old if old in ("failed_first", "error_first", "manual") else DEFAULT_SORT_SPECIAL




def get_notify_channels(cfg: dict) -> List[str]:
    """启用的通知方式列表，可多选：dingtalk（钉钉机器人）/ windows（系统通知）。

    channels 字段存过（包括空列表 = 全关）即以其为准；
    缺失时兼容旧配置，按单值 channel / enabled 推断。"""
    ding = cfg.get("dingtalk") or {}
    raw = ding.get("channels")
    if isinstance(raw, str):
        raw = [raw]
    if isinstance(raw, list):
        return [c for c in raw if c in ("dingtalk", "windows")]
    ch = str(ding.get("channel", ""))
    if ch in ("dingtalk", "windows"):
        # 旧配置单值 channel 分支也必须尊重 enabled：明确关闭就一条都不发
        return [ch] if ding.get("enabled", True) else []
    return ["dingtalk"] if ding.get("enabled", True) else []




def get_manual_order(cfg: dict) -> List[str]:
    raw = (cfg.get("check") or {}).get("manual_order") or []
    return [str(x) for x in raw]


def sort_items(items: list, mode: str, manual_order: List[str] = None,
               cfg: dict = None) -> list:
    """按排序方式返回新列表；未扫描的条目在数值排序里排在未扫扇区后面。

    传入 cfg 时「未完成 / 异常优先」会尊重首页的手动状态：
    手动标已完成 / 强制完成的游戏不前置（异常徽章仍显示，但不排到最前）。"""
    items = list(items)
    if mode == "name":
        return sorted(items, key=lambda i: i.name)
    if mode == "streak":
        return sorted(items, key=lambda i: (-int(i.streak or 0), i.name))
    if mode == "logsize":
        return sorted(items, key=lambda i: (-int(i.log_size or 0), i.name))
    if mode == "failed_first":
        # 未完成优先；未完成里带异常（onerror 等）的再排最前；
        # 手动标已完成 / 强制完成的不前置（也不按异常提前）
        def _failed(i):
            if cfg is not None:
                return effective_failed(cfg, i)
            return i.scanned and i.daily == "failed" and not i.excluded

        def _tier(i):
            if cfg is not None and manual_state_of(cfg, i) in ("done", "forced"):
                return 3
            f = _failed(i)
            if f and i.has_error:
                return 0
            if f:
                return 1
            if i.has_error:
                return 2
            return 3
        return sorted(items, key=lambda i: (_tier(i), i.name))
    if mode == "error_first":
        def _failed_ef(i):
            if cfg is not None:
                return effective_failed(cfg, i)
            return i.scanned and i.daily == "failed" and not i.excluded
        return sorted(items, key=lambda i: (
            0 if i.has_error else 1,
            0 if _failed_ef(i) else 1, i.name))
    if mode == "manual" and manual_order:
        pos = {n: idx for idx, n in enumerate(manual_order)}
        return sorted(items, key=lambda i: (pos.get(i.name, 10_000), i.name))
    return items          # default: 保持 DAILY_GAMES 定义顺序


def get_default_method(cfg: dict) -> str:
    m = str((cfg.get("check") or {}).get("default_method", DEFAULT_METHOD))
    return m if m in METHOD_KEYS else DEFAULT_METHOD


def get_default_methods(cfg: dict) -> List[str]:
    """默认判断方式列表（可多个，任一满足即算完成）。

    优先取 check.default_methods；没有则回落到单值 default_method。"""
    ck = cfg.get("check") or {}
    raw = ck.get("default_methods")
    if isinstance(raw, str):
        raw = [raw]
    keys = [m for m in (raw or []) if m in METHOD_KEYS]
    if keys:
        return keys
    return [get_default_method(cfg)]


def get_folder_map(cfg: dict) -> Dict[str, str]:
    """文件夹关键词 → 游戏显示名；内置 13 条可编辑 / 可删，用户配置叠加其上。"""
    ck = cfg.get("check") or {}
    merged = dict(FOLDER_NAME_MAP)
    removed_fm = ck.get("folder_map_removed")
    for k in (removed_fm if isinstance(removed_fm, (list, tuple, set)) else []):
        merged.pop(str(k), None)
    extra = ck.get("folder_map")
    if not isinstance(extra, dict):
        return merged
    for k, v in extra.items():
        k, v = str(k).strip(), str(v).strip()
        if k and v:
            merged[k] = v
    return merged


def set_folder_map(cfg: dict, mapping: dict) -> Dict[str, str]:
    """把界面编辑后的「完整映射表」写回配置。

    内置条目被删 / 改名时记进 folder_map_removed，否则下次启动又被内置表补回来。
    """
    ck = cfg.setdefault("check", {})
    clean: Dict[str, str] = {}
    for k, v in (mapping or {}).items():
        k, v = str(k).strip(), str(v).strip()
        if k and v:
            clean[k] = v
    removed = sorted(k for k in FOLDER_NAME_MAP if k not in clean)
    extra = {k: v for k, v in clean.items()
             if k not in FOLDER_NAME_MAP or FOLDER_NAME_MAP[k] != v}
    if removed:
        ck["folder_map_removed"] = removed
    else:
        ck.pop("folder_map_removed", None)
    ck["folder_map"] = extra
    return clean


def reset_folder_map(cfg: dict) -> Dict[str, str]:
    """恢复内置 13 条映射（清掉所有自定义与删除记录）。"""
    ck = cfg.setdefault("check", {})
    ck.pop("folder_map_removed", None)
    ck["folder_map"] = {}
    return dict(FOLDER_NAME_MAP)


def folder_keyword_hit(name: str, folder_map: dict) -> bool:
    """部分映射：文件夹名里只要包含任一关键词就算命中（大小写不敏感）。"""
    low = str(name or "").lower()
    return any(k and str(k).lower() in low for k in folder_map)


def _has_hit_subdir(path: str, folder_map: dict, excludes) -> bool:
    """该目录的子目录里是否还装着「独立游戏程序根目录」—— 用来识别分组目录。

    My-maawork 这类容器目录本身命中 "maa" 关键词（会被当成明日方舟），但它
    下面每个 MFAAxxx 子目录也都是独立游戏。只看顶层目录名会把容器当成一款游戏。

    判断「子目录是独立程序根目录」不能只看关键字命中：Maa_bbb 自带的
    MaaAgentBinary / maafw 子目录也含 "maa"，但它们不是游戏，只是同款程序的
    内部组件（旧实现把 Maa_bbb 误判成容器 → 崩坏三无错天数被踢出统计/H1）。
    所以这里要求子目录名是「MFAA 系程序根目录」形态：以 mfaa 开头，或与映射表
    键精确相等（覆盖用户自定义/非 MFAA 命名的容器）。读不到就返回 False
    （宁可保留，也不要误删）。
    """
    try:
        exact = {str(k).lower() for k in folder_map}
        for n in os.listdir(path):
            p = os.path.join(path, n)
            if not os.path.isdir(p) or is_excluded_dir(p, excludes):
                continue
            low = str(n).lower()
            if low.startswith("mfaa") or low in exact:
                return True
    except Exception:
        pass
    return False


def resolve_folder_name(name: str, folder_map: dict) -> str:
    """把程序文件夹名解析成游戏显示名：完全相等优先，否则取最长的命中关键词。

    最长优先是为了避免短关键词（如 E7 / FGO）抢走更具体的匹配。
    """
    if name in folder_map:
        return folder_map[name]
    low = str(name or "").lower()
    best = ""
    for k in folder_map:
        kk = str(k)
        if kk and kk.lower() in low and len(kk) > len(best):
            best = kk
    return folder_map.get(best, name) if best else name


def get_scan_dirs(cfg: dict) -> List[str]:
    """要扫描的自动化程序根目录（默认 D:\\Automate，可在设置里增删）。"""
    raw = (cfg.get("check") or {}).get("scan_dirs")
    if raw is None:
        return list(DEFAULT_SCAN_DIRS)
    if isinstance(raw, str):
        raw = [raw]
    elif not isinstance(raw, (list, tuple, set)):
        return list(DEFAULT_SCAN_DIRS)
    out = []
    for x in raw or []:
        s = str(x).strip()
        if s and s not in out:
            out.append(s)
    return out


def prune_missing_program(cfg: dict) -> bool:
    """程序目录不存在时，是否把它从检查清单里自动移除（默认开）。

    以前是「判定失败」：这类程序每轮报红、每轮在通知里写一次「程序不存在」，
    用户还得自己点移除，等于没处理。现在改成直接清理清单 —— 移除记录写进
    check.removed_games（程序检查规则页能「恢复已移除」），程序装回来也能找回。
    """
    ck = cfg.get("check") or {}
    if "prune_missing_program" in ck:
        return bool(ck.get("prune_missing_program"))
    # 兼容两代旧键（v1.7.15 的 fail_on_missing_root / v1.7.16 的 fail_on_missing_program）
    return bool(ck.get("fail_on_missing_program", ck.get("fail_on_missing_root", True)))


def _drive_alive(path: str) -> bool:
    """path 所在盘符（或 UNC 根）当前能否访问。

    盘没挂上时整盘程序都会「目录不存在」，这时候照清单删一遍等于把用户的
    配置全清了。只有盘符本身还能打开，才认为「这一款是真的没了」。
    """
    p = str(path or "").strip()
    if not p:
        return True
    try:
        p = os.path.abspath(p)
    except Exception:
        return True
    drive, _rest = os.path.splitdrive(p)
    root = (drive + os.sep) if drive else os.sep
    try:
        return os.path.isdir(root)
    except Exception:
        return False


def missing_program_guard(cfg: dict) -> str:
    """自动移除前的环境检查：返回非空说明这一轮不能删（原因）。

    扫描根目录一个都打不开（盘符变了 / 盘没挂上 / 权限掉了）时，几乎所有程序
    都会「不存在」，这种环境问题绝不能触发清理。
    """
    roots = [str(d) for d in get_scan_dirs(cfg) if str(d).strip()]
    if roots and not any(os.path.isdir(d) for d in roots):
        return "未发现自动化程序根目录：" + "、".join(roots)
    return ""


def program_missing(folder: str) -> bool:
    """自动化程序目录是否存在；没填目录不算「不存在」（交给规则判断）。"""
    folder = str(folder or "").strip()
    return bool(folder) and not os.path.isdir(folder)


def missing_programs(cfg: dict) -> List[str]:
    """清单里程序目录已经不存在的游戏名（程序检查规则页标红用）。"""
    return [g.name for g in all_games(cfg) if program_missing(g.folder)]


def missing_scan_roots(cfg: dict) -> List[str]:
    """配置了但当前不存在的扫描根目录。"""
    return [d for d in get_scan_dirs(cfg) if not os.path.isdir(str(d))]


def set_scan_dirs(cfg: dict, dirs: List[str]) -> List[str]:
    """写入扫描根目录；等于默认值时删掉配置项，保持配置文件干净。"""
    ck = cfg.setdefault("check", {})
    clean: List[str] = []
    for d in dirs or []:
        s = os.path.normpath(str(d).strip()) if str(d).strip() else ""
        if s and s not in clean:
            clean.append(s)
    if clean == [os.path.normpath(x) for x in DEFAULT_SCAN_DIRS]:
        ck.pop("scan_dirs", None)
    else:
        ck["scan_dirs"] = clean
    return clean


def get_scan_excludes(cfg: dict) -> List[str]:
    """扫描时要跳过的子目录（完整路径，或只写文件夹名）。"""
    raw = (cfg.get("check") or {}).get("scan_excludes") or []
    out: List[str] = []
    for x in raw:
        s = str(x).strip()
        if s and s not in out:
            out.append(s)
    return out


def set_scan_excludes(cfg: dict, items: List[str]) -> List[str]:
    ck = cfg.setdefault("check", {})
    clean: List[str] = []
    for x in items or []:
        s = str(x).strip()
        if not s:
            continue
        s = os.path.normpath(s) if (os.sep in s or "/" in s) else s
        if s not in clean:
            clean.append(s)
    if clean:
        ck["scan_excludes"] = clean
    else:
        ck.pop("scan_excludes", None)
    return clean


def is_excluded_dir(path: str, excludes: Optional[List[str]] = None,
                    cfg: Optional[dict] = None) -> bool:
    """子目录是否被排除：完整路径按路径比，单写名字的按文件夹名比。"""
    items = excludes if excludes is not None else get_scan_excludes(cfg or {})
    name = os.path.basename(os.path.normpath(path)).casefold()
    p = os.path.normpath(path).casefold()
    for x in items:
        s = str(x).strip()
        if not s:
            continue
        if os.sep in s or "/" in s:
            if os.path.normpath(s).casefold() == p:
                return True
        elif s.casefold() == name:
            return True
    return False


def get_target_folders(cfg: dict) -> List[str]:
    """异常监控要检测的文件夹名（on_error / screencap 等）。"""
    raw = (cfg.get("check") or {}).get("target_folders")
    if raw is None:
        return list(TARGET_FOLDERS)
    if isinstance(raw, str):
        raw = [raw]
    elif not isinstance(raw, (list, tuple, set)):
        return list(TARGET_FOLDERS)
    out = []
    for x in raw:
        s = str(x).strip()
        if s and s not in out:
            out.append(s)
    return out


def error_check_enabled(cfg: dict) -> bool:
    """onerror 检查总开关（游戏列表页顶部）。"""
    return bool((cfg.get("check") or {}).get("error_check", True))


# v1.10.33：异常提示范围（on_error / screencap）
#   all   = 扫描到的异常文件夹全部提示（含历史遗留，旧行为）
#   today = 只提示「当天执行产生的」——异常目录或其内文件创建时间在当天
ERROR_ALERT_SCOPES = (
    ("all", "全部提示"),
    ("today", "仅当天产生的"),
)
DEFAULT_ERROR_ALERT_SCOPE = "today"


def error_alert_scope(cfg: dict) -> str:
    """异常提示范围：all / today（缺省 today：只看当天执行产生的异常）。"""
    raw = (cfg.get("check") or {}).get("error_alert_scope")
    v = str(raw or "").strip().lower()
    return v if v in ("all", "today") else DEFAULT_ERROR_ALERT_SCOPE


def set_error_alert_scope(cfg: dict, scope: str) -> str:
    v = str(scope or "").strip().lower()
    if v not in ("all", "today"):
        v = DEFAULT_ERROR_ALERT_SCOPE
    cfg.setdefault("check", {})["error_alert_scope"] = v
    return v


def day_start_ts(now: Optional[float] = None) -> float:
    """当天 00:00:00 的时间戳（本地时区）。"""
    t = time.time() if now is None else float(now)
    lt = time.localtime(t)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def _created_ts(path: str) -> float:
    """文件/目录创建时间（Windows 上 st_ctime 即创建时间；有 st_birthtime 时优先）。"""
    st = os.stat(path)
    bt = getattr(st, "st_birthtime", None)
    return float(bt if bt is not None else st.st_ctime)


def path_created_since(path: str, since_ts: float) -> bool:
    """路径本身、或目录内任一文件/子目录的创建时间是否 >= since_ts。"""
    try:
        if _created_ts(path) >= since_ts:
            return True
    except OSError:
        return False
    if os.path.isdir(path):
        for dirpath, dirnames, filenames in os.walk(path):
            for name in dirnames:
                try:
                    if _created_ts(os.path.join(dirpath, name)) >= since_ts:
                        return True
                except OSError:
                    pass
            for name in filenames:
                try:
                    if _created_ts(os.path.join(dirpath, name)) >= since_ts:
                        return True
                except OSError:
                    pass
    return False


def _path_created_since(path: str, since_ts: float) -> bool:
    return path_created_since(path, since_ts)


def game_error_check_enabled(cfg: dict, name: str) -> bool:
    """某款游戏是否启用 onerror 检查：总开关 AND 该游戏的单独开关。

    单独开关缺省视为开启（老配置没有 error_check_map 时行为完全不变）。
    """
    if not error_check_enabled(cfg):
        return False
    raw = (cfg.get("check") or {}).get("error_check_map") or {}
    if isinstance(raw, dict) and name in raw:
        return bool(raw[name])
    return True


def set_game_error_check(cfg: dict, name: str, enabled: bool) -> None:
    """设置某款游戏的 onerror 开关；开启时删掉覆盖项回到「跟随总开关」。"""
    ck = cfg.setdefault("check", {})
    m = ck.get("error_check_map")
    if not isinstance(m, dict):
        m = {}
        ck["error_check_map"] = m
    if enabled:
        m.pop(name, None)
    else:
        m[name] = False


def log_threshold_check_enabled(cfg: dict) -> bool:
    """是否启用日志体积阈值检查（关掉后不再产生「存疑」）。"""
    return bool((cfg.get("check") or {}).get("log_threshold_check", True))


def streak_check_enabled(cfg: dict) -> bool:
    """是否统计 / 展示无错天数（关掉后不清零、不累加、不写通知里的天数段）。"""
    return bool((cfg.get("check") or {}).get("streak_check", True))


def log_folder_check_enabled(cfg: dict) -> bool:
    return bool((cfg.get("check") or {}).get("log_folder_check", True))


def parse_folder_names(raw) -> List[str]:
    """清洗「日志文件夹名」输入：只留单层文件夹名，挡掉路径与 . / ..。"""
    if isinstance(raw, (list, tuple)):
        parts = [str(x) for x in raw]
    else:
        s = str(raw or "").replace("，", ",").replace("、", ",").replace(";", ",")
        parts = s.split(",")
    out: List[str] = []
    for x in parts:
        name = str(x).strip().strip("/\\")
        if not name or name in (".", "..") or os.sep in name or "/" in name or "\\" in name:
            continue
        if name.lower() not in {y.lower() for y in out}:
            out.append(name)
    return out


def get_log_folders(cfg: dict) -> List[str]:
    """生效的日志文件夹名列表（全局设置；规则不再单独指定目录）。"""
    raw = (cfg.get("check") or {}).get("log_folders")
    if raw is None:
        return list(DEFAULT_LOG_FOLDERS)
    return parse_folder_names(raw)


def set_log_folders(cfg: dict, folders) -> List[str]:
    """写入全局日志文件夹列表；等于默认值时删掉配置，保持文件干净。"""
    clean = parse_folder_names(folders)
    ck = cfg.setdefault("check", {})
    if clean == DEFAULT_LOG_FOLDERS:
        ck.pop("log_folders", None)
    else:
        ck["log_folders"] = clean
    return clean


def program_dir_of(folder: str, cfg: Optional[dict] = None) -> str:
    """由「自动化程序目录」推出程序根目录。

    新版直接填程序根目录（...\\MFAAFGO），原样返回；旧版填的是日志子目录
    （...\\MFAAFGO\\logs），自动往上退一层，让老配置里的自定义游戏不用手动迁移。
    """
    p = os.path.normpath(str(folder or "").strip())
    if not p:
        return ""
    names = {x.lower() for x in DEFAULT_LOG_FOLDERS}
    if cfg:
        names |= {x.lower() for x in get_log_folders(cfg)}
    return os.path.dirname(p) if os.path.basename(p).lower() in names else p


# ---------- 关注列表：手动标记（已修复 / 手动状态 / 强制已完成，均当日有效） ----------

VALID_MANUAL_STATES = ("done", "failed", "forced")


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _manual_raw(cfg: dict) -> dict:
    raw = (cfg.get("check") or {}).get("manual_states") or {}
    return raw if isinstance(raw, dict) else {}


def migrate_check_rules_v11019(cfg: dict) -> bool:
    """v1.10.19 一次性迁移：r_maa 完成关键字补充队列自动模式的成功标记。

    M9A 手动运行成功写「任务已全部完成！」，队列 --autostart 自动运行成功只写
    「停止前状态：SUCCEEDED」——旧关键字会把自动跑完的判成未完成。仅在关键字
    仍是旧默认值时升级，用户自定义过的不动。返回是否改动。
    """
    ck = cfg.get("check")
    if not isinstance(ck, dict):
        return False
    changed = False
    for r in (ck.get("rules") or []):
        if not isinstance(r, dict) or r.get("id") != "r_maa":
            continue
        kw = str(r.get("keyword") or "").strip()
        if kw == "任务已全部完成":
            r["keyword"] = "任务已全部完成|停止前状态：SUCCEEDED"
            changed = True
    return changed


def migrate_check_rules_v11022(cfg: dict) -> bool:
    """v1.10.22 一次性迁移：修正绝区零 r_zzz 的过期关键字与扫描范围。

    ZZZ-onedragon 日志落在 .log\\log.txt（.txt 后缀），旧规则沿用默认 .log
    后缀只扫到 python_launcher_framework.log，且关键字「指令[ 活跃度奖励 ]
    执行成功 返回状态 成功」在新版日志里已不再出现，导致永远判失败。
    仅升级仍是旧默认值的规则，用户自定义过的不动。返回是否改动。
    """
    ck = cfg.get("check")
    if not isinstance(ck, dict):
        return False
    changed = False
    old_kw = "指令[ 活跃度奖励 ] 执行成功 返回状态 成功"
    new_kw = "指令[ 一条龙 ] 执行成功 返回状态 全部结束|应用已完成 活跃度奖励"
    old_name = "绝区零 · 活跃度奖励成功"
    old_note = "ZZZ-onedragon 的指令执行结果"
    new_note = ("ZZZ-onedragon 的真实日志在 .log\\log.txt（不是 .log 后缀）："
                "一条龙整轮收尾写「指令[ 一条龙 ] 执行成功 返回状态 全部结束」，"
                "活跃度奖励写完写「应用已完成 活跃度奖励」，任一命中即可。")
    for r in (ck.get("rules") or []):
        if not isinstance(r, dict) or r.get("id") != "r_zzz":
            continue
        kw = str(r.get("keyword") or "").strip()
        name = str(r.get("name") or "").strip()
        note = str(r.get("note") or "").strip()
        # 关键字、扫描范围、名称/说明各自独立判断：只升级仍是旧默认值的那部分，
        # 用户自定义过的字段原样保留（旧实现只看关键字或范围，会连带覆盖名称/说明）
        if kw == old_kw:
            r["keyword"] = new_kw
            if name in ("", old_name):
                r["name"] = "绝区零 · 一条龙/活跃度完成"
            if note in ("", old_note):
                r["note"] = new_note
            changed = True
        old_scope = (not r.get("advanced") and not str(r.get("ext") or "").strip()
                     and not str(r.get("scan_folder") or "").strip())
        if old_scope:
            r["ext"] = ".txt"
            r["advanced"] = True
            r["scan_folder"] = ".log"
            changed = True
    return changed


def migrate_manual_states(cfg: dict) -> None:
    """旧格式（游戏名 → 状态字符串）升级为带日期的 dict；无日期视为今天打的。"""
    raw = _manual_raw(cfg)
    if not any(isinstance(v, str) for v in raw.values()):
        return
    out = {}
    for k, v in raw.items():
        if isinstance(v, dict):
            out[str(k)] = v
        elif v in ("done", "failed"):
            out[str(k)] = {"state": v, "date": _today()}
    ck = cfg.setdefault("check", {})
    if out:
        ck["manual_states"] = out
    else:
        ck.pop("manual_states", None)


def expire_marks(cfg: dict) -> bool:
    """首页右键的记号只有当天有效：次日（0 点后）自动清除。

    覆盖 fixed_marks（已修复）与 manual_states（已完成/未完成/强制已完成）。
    返回是否有变化（调用方据此决定要不要落盘）。"""
    today = _today()
    ck = cfg.setdefault("check", {})
    changed = False
    fm = get_fixed_marks(cfg)
    keep_fm = {k: v for k, v in fm.items() if str(v)[:10] == today}
    if len(keep_fm) != len(fm):
        changed = True
    if keep_fm:
        ck["fixed_marks"] = keep_fm
    else:
        ck.pop("fixed_marks", None)
    raw = _manual_raw(cfg)
    keep_ms = {k: v for k, v in raw.items()
               if isinstance(v, dict) and str(v.get("date") or "")[:10] == today}
    if len(keep_ms) != len(raw):
        changed = True
    if keep_ms:
        ck["manual_states"] = keep_ms
    else:
        ck.pop("manual_states", None)
    return changed


def get_fixed_marks(cfg: dict) -> Dict[str, str]:
    raw = (cfg.get("check") or {}).get("fixed_marks") or {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if str(k).strip()}


def is_fixed(cfg: dict, game) -> bool:
    """「已修复」标记：只有当天打的才算数（次日 0 点自动失效）。"""
    name = game if isinstance(game, str) else game.name
    return get_fixed_marks(cfg).get(name, "")[:10] == _today()


def set_fixed(cfg: dict, name: str, on: bool) -> bool:
    """标记只是加个状态，不把游戏移出关注列表；再点一次即可取消。次日失效。"""
    ck = cfg.setdefault("check", {})
    marks = get_fixed_marks(cfg)
    if on:
        marks[name] = _today()
    else:
        marks.pop(name, None)
    ck["fixed_marks"] = marks
    return bool(on)


def get_manual_states(cfg: dict) -> Dict[str, str]:
    """首页右键的手动状态：游戏名 → done / failed / forced（只算今天的）。"""
    out: Dict[str, str] = {}
    for k, v in _manual_raw(cfg).items():
        state = v.get("state") if isinstance(v, dict) else v
        date = str(v.get("date") or "") if isinstance(v, dict) else ""
        if state in VALID_MANUAL_STATES and date == _today():
            out[str(k)] = state
    return out


def manual_state_of(cfg: dict, name) -> str:
    name = name if isinstance(name, str) else name.name
    return get_manual_states(cfg).get(name, "")


def set_manual_state(cfg: dict, name, state) -> None:
    """首页右键设置手动状态：done / failed / forced（强制已完成）。

    state 为其它值则清除该游戏的覆盖。所有记号次日 0 点自动失效。"""
    name = name if isinstance(name, str) else name.name
    ck = cfg.setdefault("check", {})
    raw = dict(_manual_raw(cfg))
    if state in VALID_MANUAL_STATES:
        raw[name] = {"state": state, "date": _today()}
    else:
        raw.pop(name, None)
    if raw:
        ck["manual_states"] = raw
    else:
        ck.pop("manual_states", None)


def clear_manual_states(cfg: dict) -> None:
    """清空全部手动状态（保留兼容；正常流程改用 expire_marks 按日期清理）。"""
    ck = cfg.setdefault("check", {})
    ck.pop("manual_states", None)


def home_attention_visible(cfg: dict, i) -> bool:
    """游戏是否参与首页「需要关注」体系（统计卡片 / 标题 / 关注列表 / 托盘角标）。

    已排除、或首页右键标了「强制已完成」的游戏完全不参与：它的异常、未完成、
    存疑都不再显示，也不计入「N 个游戏需要关注」。手动「已完成」(done) 不在此列——
    它只是不再算未完成，异常徽章仍会提醒。记号次日 0 点失效后自动回来。"""
    if i.excluded:
        return False
    return manual_state_of(cfg, i) != "forced"


def effective_failed(cfg: dict, i) -> bool:
    """考虑手动覆盖后的「未完成」判定（排序 / 关注列表 / 统计都用它）。

    强制已完成 / 手动已完成 → 永远不算未完成；手动未完成 → 算。"""
    ms = manual_state_of(cfg, i)
    if ms == "failed":
        return not i.excluded
    if ms in ("done", "forced"):
        return False
    return bool(i.scanned and i.daily == "failed" and not i.excluded)


def get_summary_sort(cfg: dict) -> str:
    mode = str((cfg.get("check") or {}).get("summary_sort") or DEFAULT_SUMMARY_SORT)
    return mode if mode in dict(SUMMARY_SORTS) else DEFAULT_SUMMARY_SORT


def sort_summary_items(items: list, cfg: dict, mode: str = "") -> list:
    """关注列表排序。默认「未完成优先」：未完成 → 异常 → 其它 → 已修复（倒数第二）→ 存疑（最后）。"""
    mode = mode or get_summary_sort(cfg)
    if mode == "default":
        return sort_items(items, "failed_first", cfg=cfg)
    if mode == "name":
        return sorted(items, key=lambda i: i.name)

    def tier(i) -> int:
        if effective_failed(cfg, i):
            return 0          # 未完成最优先（即使被标了已修复——还没做完的先看见）
        if mode == "fixed_last":
            if i.has_error:
                return 1
            if i.suspicious:
                return 3
            if is_fixed(cfg, i):
                return 9      # 已修复置底
            return 2
        if is_fixed(cfg, i):
            return 8          # 已修复倒数第二
        if i.has_error:
            return 1
        if i.suspicious:
            return 9          # 存疑最后
        return 2

    return sorted(items, key=lambda i: (tier(i), i.name))


def get_excluded(cfg: dict) -> List[str]:
    raw = (cfg.get("check") or {}).get("excluded") or []
    if isinstance(raw, str):
        raw = [raw]
    elif not isinstance(raw, (list, tuple, set)):
        return []
    return [str(x) for x in raw]


def format_size(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes} B"


# ==================== 引擎 ====================

_ZERO_DURATION_MARK = "用时 0h 0m 0s"
_CTRL_FAIL_MARKS = ("初始化控制器失败", "初始化控制器时发生错误")
# 行首时间戳：[2026-12-30 08:01:38.203][INF] …（MFAA / MAA / MFW 日志通用格式）
_LINE_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})")


def _keyword_hit_valid(path: str, kw: str, window_start: Optional[float] = None) -> bool:
    """关键字命中后排除 MFAA 的「假完成」与「窗口外的旧日志」干扰。

    MFAA 控制器初始化失败（如 Win32 控制器未选择窗口）时仍会打印：
        停止前状态：SUCCEEDED
        任务已全部完成！
        (用时 0h 0m 0s)
    这些行会让「任务已全部完成|停止前状态：SUCCEEDED」在日志检查/队列周期
    判定被误判为完成（2026-12-30 凌晨 4 个 PC 前台项即因此假成功）。

    v1.10.40：window_start 给出时，按行首 [YYYY-MM-DD HH:MM:SS] 只认窗口内
    （>= window_start）的行。MFAA 的 debug/maafw.log 等调试日志跨天累积在同一个
    文件里（如 12-29、12-30 合在一起），当天运行把文件 mtime 刷新后，整篇扫描
    会把昨天的 SUCCEEDED 当成今天的完成；按行时间戳过滤即可只认当天/当周期。
    没有行时间戳的日志（或无法解析）维持原有「整文件命中即有效」行为。
    """
    if not _file_contains(path, kw):
        return False
    need_fake_check = ("任务已全部完成" in kw) or ("停止前状态" in kw)
    has_fake_mark = need_fake_check and any(
        _file_contains(path, m) for m in (_ZERO_DURATION_MARK,) + _CTRL_FAIL_MARKS)
    if window_start is None and not has_fake_mark:
        return True
    try:
        with open(path, "rb") as f:
            raw = f.read()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("gb18030", errors="replace")
        lines = text.splitlines()
    except OSError:
        return True
    ctrl_failed = False
    cur_ts: Optional[float] = None
    seen_ts = False
    ts_cache: Dict[str, float] = {}
    for i, line in enumerate(lines):
        m = _LINE_TS_RE.match(line)
        if m:
            key = m.group(1) + " " + m.group(2)
            ts = ts_cache.get(key)
            if ts is None:
                try:
                    ts = time.mktime(time.strptime(key, "%Y-%m-%d %H:%M:%S"))
                except (ValueError, OverflowError):
                    ts = None
                if ts is not None:
                    ts_cache[key] = ts
            if ts is not None:
                cur_ts = ts
                seen_ts = True
        # 有时间的日志行按时间判断窗口；文件里还没有出现过时间戳时不做窗口过滤
        in_window = (window_start is None or not seen_ts
                     or cur_ts is None or cur_ts >= window_start)
        if in_window:
            if ("启动任务开始" in line or "开始任务：" in line
                    or "准备执行任务队列" in line):
                ctrl_failed = False
            if "初始化控制器失败" in line or "初始化控制器时发生错误" in line:
                ctrl_failed = True
        if kw not in line:
            continue
        if not in_window:
            continue
        # 用时行可能在命中行的下一行，向后多看两行
        if _ZERO_DURATION_MARK in "\n".join(lines[i:i + 3]):
            continue
        if ctrl_failed:
            continue
        return True
    return False


def _file_contains(path: str, target: str) -> bool:
    """分块读取判断文件是否含关键字，避免超大日志一次性 read() 撑爆内存。

    保留 len(target)-1 字节重叠处理跨块命中；同时兼容 GBK 等非 UTF-8 中文日志。"""
    need = target.encode("utf-8")
    if not need:
        return False
    overlap = len(need) - 1
    with open(path, "rb") as f:
        buf = b""
        while True:
            chunk = f.read(256 * 1024)
            if not chunk:
                break
            if overlap > 0:
                data = buf + chunk
                buf = chunk[-overlap:] if len(chunk) > overlap else chunk
            else:
                data = chunk
            if need in data:
                return True
        # 兜底：如果 UTF-8 字节没命中，可能是 GBK 编码，再按 GBK 试一次
        if _contains_gbk(path, target):
            return True
    return False


def _contains_gbk(path: str, target: str) -> bool:
    """GBK 等非 UTF-8 日志的分块扫描：读完整文件、逐块解码查找。

    块边界保留 4 字节重叠（GB18030 最长单字 4 字节）防跨块截断；
    不再只读头部 2MB —— 大日志的关键字通常在文件尾部（最新状态追加在末尾），
    只扫头部会把「已完成」漏判成「未完成」。
    """
    try:
        tail = b""
        with open(path, "rb") as f:
            while True:
                chunk = f.read(256 * 1024)
                if not chunk:
                    break
                data = tail + chunk
                tail = chunk[-4:] if len(chunk) > 4 else chunk
                for enc in ("gb18030", "gbk", "utf-8-sig"):
                    try:
                        if target in data.decode(enc, errors="replace"):
                            return True
                    except Exception:
                        continue
    except Exception:
        pass
    return False


_ERROR_STATE_LOCK = threading.RLock()


class Engine:
    """扫描 / 检查引擎。耗时操作在 worker 线程里跑，cancel 可中途停止。"""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.cancel = threading.Event()
        self.state: Dict = {}
        # H13（v1.7.33）：本轮检查的「逻辑日期」基准（epoch 秒）。
        # 检查开始时刻定格，keyword_today / file_today / log_today / 无错天数
        # 全部以它为「今天」，避免跨午夜运行（23:5x 启动、00:0x 扫完）时
        # 同一轮内用最新时间反复判断、把刚写的日志判成「昨天」。
        # 0.0 = 尚未开始整轮（单款重扫/首次被调用时按当前时刻兜底生成）。
        self._check_date: float = 0.0
        # 上一轮「未发现自动化程序根目录」的原因（空 = 正常扫到了）；
        # 推送消息里要带上它，否则群里只看到一堆未完成、不知道是盘没挂上
        self.missing_root_reason = ""
        # 上一轮「程序目录不存在」的程序名 → 目录（通知里写「程序不存在」，页面标红）
        self.missing_programs: Dict[str, str] = {}
        # 其中：pruned 是本轮已自动从清单移除的；skipped_missing 是环境问题
        # （盘符没挂上 / 根目录找不到）跳过、没敢删的
        self.pruned: List[str] = []
        self.skipped_missing: Dict[str, str] = {}
        # v1.10.26：按队列刷新时间覆盖某些游戏的「当日」窗口起点（epoch 秒）
        self.since_overrides: Dict[str, float] = {}

    # ---------- H13：检查基准「今天」 ----------
    def _today_key(self, what: str = "date") -> str:
        """本轮检查的基准日期 / 年月日三元组，检查开始时刻定格。

        keyword_today / file_today / log_today / 无错天数全部以它为「今天」，
        避免跨午夜运行时（23:5x 启动、00:0x 扫完）用最新时间反复判断，
        把同一轮刚写的日志误判成「昨天」。

        what="date" 返回 "YYYY-MM-DD"；what="yday" 返回 (tm_yday, tm_year)。
        基准未开始整轮（单款重扫 / 首次调用）时按当前时刻兜底生成：
        单款重扫没有 run_check 刷新，常驻实例跨午夜后仍能立刻用新日期，
        不会沿用启动日的旧基准。
        """
        base = self._check_date if self._check_date > 0 else time.time()
        lt = time.localtime(base)
        if what == "yday":
            return (lt.tm_yday, lt.tm_year)
        return time.strftime("%Y-%m-%d", lt)

    # ---------- 状态文件（检测数据目录，默认在程序根目录） ----------
    def _cache_root(self) -> str:
        # 与推送状态共用同一个目录解析，避免两处规则不一致
        return data_root(self.cfg)

    def _state_path(self) -> str:
        return os.path.join(self._cache_root(), "error_detect_state.json")

    def _log_path(self) -> str:
        return os.path.join(self._cache_root(), "DailyCheck.txt")

    def load_error_state(self) -> Dict:
        default = {"games": {}, "game_last_dates": {}, "last_run_date": None}
        try:
            with open(self._state_path(), "r", encoding="utf-8") as f:
                state = json.load(f)
            if not isinstance(state, dict):
                raise ValueError("状态文件顶层不是对象")
            for k, v in default.items():
                state.setdefault(k, v)
            # 逐字段规整：坏字段只丢那一个，不让整份状态被当成损坏而清零
            # （用户攒了很久的无错天数）。games 的值必须是可比较的整数，
            # game_last_dates 必须是对象，否则 update_streaks / 回填 streak 崩。
            raw_games = state.get("games")
            games: Dict[str, int] = {}
            if isinstance(raw_games, dict):
                for k, v in raw_games.items():
                    try:
                        games[str(k)] = max(0, int(v))
                    except (TypeError, ValueError, OverflowError):
                        continue
            state["games"] = games
            raw_dates = state.get("game_last_dates")
            dates: Dict[str, str] = {}
            if isinstance(raw_dates, dict):
                for k, v in raw_dates.items():
                    if isinstance(v, str) and v.strip():
                        dates[str(k)] = v.strip()[:32]
            state["game_last_dates"] = dates
            if not isinstance(state.get("last_run_date"), str):
                state["last_run_date"] = None
            return state
        except Exception:
            # 和 config.json 一样留个现场：连续无错天数是用户攒了很久的徽章，
            # 损坏时静默归零、下一轮又被正常写盘覆盖就再也找不回来了
            try:
                p = self._state_path()
                if os.path.exists(p):
                    shutil.copy2(p, p + ".corrupt")
            except Exception:
                pass
            return default

    def save_error_state(self, state: Dict) -> None:
        """原子写状态：写一半崩溃会导致连续无错天数/错误记录丢失。

        与 config.json 同样的理由加进程内锁 + 按 pid 命名临时文件：检查线程写
        这里、界面线程写配置，两个进程/线程撞上同一个 .tmp 会互相截断。
        """
        with _ERROR_STATE_LOCK:
            os.makedirs(self._cache_root(), exist_ok=True)
            p = self._state_path()
            tmp = "%s.%d.tmp" % (p, os.getpid())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)

    def save_daily_log(self, success: List[str], failed: List[str],
                       suspicious: Dict[str, int]) -> None:
        try:
            os.makedirs(self._cache_root(), exist_ok=True)
            now = time.localtime()
            lines = [
                "=" * 50,
                f"游戏日常检测报告 - {time.strftime('%Y年%m月%d日', now)}",
                f"检测时间: {time.strftime('%Y-%m-%d %H:%M:%S', now)}",
                "=" * 50,
                "",
                "【未完成的游戏】",
            ]
            lines += [f"  [X] {g}日常未完成！" for g in failed] if failed else ["  无"]
            lines += ["", "【已完成的游戏】"]
            lines += [f"  [OK] {g}日常已完成！" for g in success] if success else ["  无"]
            lines += ["", "【存疑】",
                      "  " + "、".join(suspicious) if suspicious else "  无",
                      "", "=" * 50]
            # 原子写：检查进行中用户打开 DailyCheck.txt 查看时，
            # 直接 open 截断会让对方读到半截文件；临时文件 + os.replace 一次成形
            p = self._log_path()
            tmp = "%s.%d.tmp" % (p, os.getpid())
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(lines))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
        except Exception:
            pass

    # ---------- 收集条目 ----------
    def collect(self) -> List[Game]:
        self.state = self.load_error_state()
        streaks: Dict[str, int] = self.state.get("games", {}) or {}
        excluded = set(get_excluded(self.cfg))
        games: List[Game] = []
        # 判定归属必须用「当前扫描目录」，不能用写死的默认目录，
        # 否则设置里新增的根目录下游戏拿不到存疑/日志体积/无错天数。
        scan_roots = [os.path.normpath(d).lower()
                      for d in get_scan_dirs(self.cfg) if str(d).strip()]
        for g in all_games(self.cfg):
            program_dir = program_dir_of(g.folder, self.cfg)
            pd = os.path.normpath(program_dir).lower()
            rule = rule_of(self.cfg, g.name)
            it = Game(
                key=g.name, name=g.name, folder=g.folder,
                target=rule_keyword(rule, g), extension=rule_ext(rule, g),
                success_message=g.success_message,
                program_dir=program_dir,
                program_exists=not program_missing(program_dir),
                is_maawork=any(pd == b or pd.startswith(b + os.sep) for b in scan_roots),
                streak=int(streaks.get(g.name, 0) or 0)
                if streak_check_enabled(self.cfg) else 0,
            )
            it.excluded = g.name in excluded
            if it.excluded:
                it.detail = "已排除，不参与检查"
            it.rule = rule_text(self.cfg, it, rule)
            games.append(it)
        return games

    # ---------- 单游戏扫描 ----------
    @staticmethod
    def _day_start(ts: Optional[float] = None) -> float:
        """基准时刻所在自然日的本地 00:00（epoch 秒）。"""
        lt = time.localtime(ts if ts is not None else time.time())
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))

    @staticmethod
    def _files_with_mtime(folder: str, ext: Optional[str],
                          window_start: float) -> List[Tuple[str, float, str]]:
        """列出窗口起点之后修改过的日志文件 [(文件名, mtime, 完整路径)]，按 mtime 倒序。"""
        if not os.path.isdir(folder):
            return []
        try:
            names = [f for f in os.listdir(folder)
                     if os.path.isfile(os.path.join(folder, f)) and not f.startswith(".")]
        except OSError:
            return []
        exts = parse_exts(ext)
        if exts:
            names = [f for f in names
                     if any(f.lower().endswith(e) for e in exts)]
        out: List[Tuple[str, float, str]] = []
        for f in names:
            path = os.path.join(folder, f)
            try:
                mt = os.path.getmtime(path)
            except OSError:
                continue
            if mt >= window_start:
                out.append((f, mt, path))
        out.sort(key=lambda x: x[1], reverse=True)
        return out

    @staticmethod
    def _files_of(folder: str, ext: Optional[str], today_only: bool = False,
                  base_time: Optional[float] = None,
                  window_start: Optional[float] = None) -> List[str]:
        """列出符合条件、且修改时间不早于窗口起点的日志文件（按 mtime 倒序）。

        window_start：窗口起点（epoch 秒）；缺省按 base_time 所在自然日 00:00。
        today_only 仅为兼容旧调用保留：v1.10.26 起所有判定都只核对当日日志。
        """
        if window_start is None:
            window_start = Engine._day_start(base_time)
        return [name for name, _mt, _p in
                Engine._files_with_mtime(folder, ext, window_start)]

    @classmethod
    def _search_files_detail(cls, folder: str, target: str, ext: Optional[str],
                             method: str = "keyword",
                             window_start: Optional[float] = None,
                             base_time: Optional[float] = None
                             ) -> Tuple[bool, int, str, float]:
        """日志判定详细结果：(是否满足, 扫描文件数, 错误, 命中文件 mtime)。

        v1.10.26：所有方式都只看「窗口内」（默认当天 00:00 起）修改的日志；
        keyword / keyword_today 按 mtime 从新到旧读，首个命中即最新命中时间。
        """
        if window_start is None:
            window_start = cls._day_start(base_time)
        if not os.path.exists(folder):
            return False, 0, f"自动化程序日志文件夹不存在：{folder}", 0.0
        # 空关键字必须拒绝："" in 任意字符串恒为真，会让「未绑定规则」的游戏只要
        # 目录里有文件就被误判成「日常完成」
        # v1.10.19：多个关键字用 | 分隔（任一命中即算完成）——M9A 手动运行写
        # 「任务已全部完成」而队列自动运行成功只写「停止前状态：SUCCEEDED」
        items = cls._files_with_mtime(folder, ext, window_start)
        if method == "log_today":
            if items:
                return True, len(items), "", float(items[0][1])
            return False, 0, "", 0.0
        kws = [k.strip() for k in str(target or "").split("|") if k.strip()]
        if not kws:
            return False, 0, "未设置完成关键字", 0.0
        scanned = 0
        try:
            for _name, mt, path in items:
                try:
                    scanned += 1
                    if any(_keyword_hit_valid(path, kw, window_start=window_start)
                           for kw in kws):
                        return True, scanned, "", float(mt)
                except Exception:
                    continue
            return False, scanned, "", 0.0
        except Exception as e:
            return False, scanned, str(e), 0.0

    @classmethod
    def _search_in_files(cls, folder: str, target: str, ext: Optional[str],
                         method: str = "keyword",
                         base_time: Optional[float] = None) -> Tuple[bool, int, str]:
        """兼容包装：只核对 base_time 当天修改的日志。"""
        ok, n, err, _ts = cls._search_files_detail(
            folder, target, ext, method, base_time=base_time)
        return ok, n, err

    @staticmethod
    def _log_folder_size(folder: str, ext: str = ".log") -> int:
        if not folder or not os.path.isdir(folder):
            return 0
        total = 0
        try:
            for name in os.listdir(folder):
                path = os.path.join(folder, name)
                if not os.path.isfile(path):
                    continue
                if not name.lower().endswith(ext.lower()):
                    continue
                try:
                    total += os.path.getsize(path)
                except OSError:
                    continue
        except OSError:
            pass
        return total

    @classmethod
    def _match_method_detail(cls, folder: str, ext: Optional[str], method: str,
                             keyword: str, file_target: str,
                             base_time: Optional[float] = None,
                             window_start: Optional[float] = None
                             ) -> Tuple[bool, int, str, float]:
        """单种判断方式的判定：(是否满足, 扫描文件数, 错误, 命中文件 mtime)。

        v1.10.26：全部方式统一只核对「窗口内」（默认当天 00:00 起）修改的文件。
        """
        if window_start is None:
            window_start = cls._day_start(base_time)
        if method in FILE_METHODS:
            if not file_target:
                return False, 0, "未设置目标文件名", 0.0
            if not os.path.isdir(folder):
                return False, 0, f"自动化程序日志文件夹不存在：{folder}", 0.0
            path = os.path.join(folder, file_target)
            if not os.path.exists(path):
                return False, 0, "", 0.0
            try:
                mt = os.path.getmtime(path)
            except OSError:
                return False, 1, "", 0.0
            if mt < window_start:
                return False, 1, "", 0.0
            return True, 1, "", float(mt)
        return cls._search_files_detail(folder, keyword, ext, method,
                                        window_start=window_start,
                                        base_time=base_time)

    @classmethod
    def _match_method(cls, folder: str, ext: Optional[str], method: str,
                      keyword: str, file_target: str,
                      base_time: Optional[float] = None) -> Tuple[bool, int, str]:
        """兼容包装：只核对 base_time 当天修改的文件。"""
        ok, n, err, _ts = cls._match_method_detail(
            folder, ext, method, keyword, file_target, base_time=base_time)
        return ok, n, err

    def _candidate_folders(self, it: Game, rule: dict) -> List[str]:
        """日志文件夹判定：自动化程序目录 + 它下面指定的几个日志文件夹。

        folder 现在是程序根目录；旧配置若仍指向日志子目录，它本身就是一个候选。
        只列这些目录的顶层文件，不递归子目录，也不会去翻程序里的其它文件夹。

        高级规则（v1.7.15）：只用规则里写的目录，不再套默认的 logs/log/debug/.log，
        也不再扫程序根目录 —— 用户显式指定了「去哪儿找」，就按他说的找。
        """
        adv = rule_scan_folders(rule, it.program_dir)
        if adv:
            return adv
        folders = [it.folder]
        if not log_folder_check_enabled(self.cfg):
            return folders
        seen = {os.path.normcase(os.path.normpath(it.folder))}
        for name in get_log_folders(self.cfg):
            p = name if os.path.isabs(name) else os.path.join(it.program_dir, name)
            p = os.path.normpath(p)
            key = os.path.normcase(p)
            if key not in seen:
                seen.add(key)
                folders.append(p)
        return folders

    @staticmethod
    def _mark_missing_program(it: Game, path: str = "", note: str = "") -> None:
        """程序目录不存在时的统一展示：标清原因，不算「日常没做完」。

        真正的清单清理在 run_check 里做（整轮检查才够判断盘符是否可用）；
        单款重扫只标状态，不动配置，免得用户正在改规则时清单被清掉。
        无错天数故意不动：程序临时被挪走 / 盘没挂上不该把攒了几十天的连续
        无错直接清零，程序回来再照常统计。
        """
        where = str(path or it.program_dir or it.folder or "").strip()
        it.daily = "unknown"
        it.detail = f"程序不存在：{where}" + (f"（{note}）" if note else "")
        it.files_scanned = 0
        it.log_size = 0
        it.suspicious = False
        # 程序都没了，上一轮的异常徽章（on_error / screencap）自然失效；
        # 不清掉的话首页会出现「程序不存在 + 异常红点」并存的自相矛盾展示。
        it.error_flags.clear()
        it.scanned = True
        it.state = "done"

    def _scan_game_window(self, it: Game, rule: dict, base_time: float,
                          window_start: float) -> Tuple[bool, float, int, List[str], List[str], bool]:
        """按给定窗口起点扫描一款游戏，返回
        (done, match_ts, scanned, errs, methods, folder_exists)。"""
        methods = rule.get("methods") or [DEFAULT_METHOD]
        file_target = str(rule.get("file_target") or "").strip()
        folders = self._candidate_folders(it, rule)
        done = False
        match_ts = 0.0
        scanned = 0
        errs: List[str] = []
        for m in methods:
            for idx, folder in enumerate(folders):
                ok, n, err, ts = self._match_method_detail(
                    folder, it.extension, m, it.target, file_target,
                    base_time=base_time, window_start=window_start)
                scanned += n
                if err and idx == 0:
                    errs.append(err)
                if ok:
                    done = True
                    match_ts = max(match_ts, ts)
                    break
            if done:
                break
        return done, match_ts, scanned, errs, methods, any(
            os.path.isdir(f) for f in folders)

    def scan_item(self, it: Game) -> None:
        """检查单个游戏：逐个尝试判断方式 × 允许的日志文件夹，任一满足即算完成。

        v1.10.26：所有判断方式都只核对当天修改过的日志；队列等场景可通过
        since_overrides 给某款游戏指定窗口起点（按日常刷新时间）。
        """
        it.state = "running"
        # 程序目录是否存在，每款都当场核一遍：单款重扫（改规则 / 加游戏）也走这里，
        # 不能只靠 run_check 开头那次判断。
        it.program_exists = not program_missing(it.program_dir or it.folder)
        if not it.program_exists:
            self._mark_missing_program(it)
            return
        rule = rule_of(self.cfg, it.name)
        folders = self._candidate_folders(it, rule)
        it.rule = rule_text(self.cfg, it, rule)
        base_time = self._check_date if self._check_date > 0 else time.time()
        ws = self.since_overrides.get(it.name)
        if ws is None:
            ws = self._day_start(base_time)
        done, match_ts, scanned, errs, methods, folder_exists = self._scan_game_window(
            it, rule, base_time, float(ws))
        file_target = str(rule.get("file_target") or "").strip()
        it.files_scanned = scanned
        it.match_ts = float(match_ts if done else 0.0)
        it.daily = "done" if done else "failed"
        if errs and not done:
            it.detail = "；".join(errs)
        elif done:
            it.detail = it.success_message
        else:
            it.detail = describe_failure(
                it.target, it.extension, methods, file_target, scanned, folder_exists)
        it.log_size = self._log_folder_size(it.debug_dir) if it.is_maawork else 0
        it.threshold_mb = get_threshold_mb(self.cfg, it.name)
        it.scanned = True
        it.state = "done"

    def scan_cycle(self, game_name: str, since_ts: float,
                   now: Optional[float] = None) -> Tuple[bool, float, str]:
        """按「since_ts 起（日常刷新时间）」窗口检查单款游戏的日志完成情况。

        返回 (done, match_ts, detail)。不改页面/历史/无错天数；队列执行前与
        自动重跑判定时调用，用于「按程序日常刷新时间核对当周期日志」。
        """
        g = next((x for x in all_games(self.cfg) if x.name == game_name), None)
        if g is None:
            return False, 0.0, "未找到对应检查项目"
        base_time = now if now is not None else time.time()
        program_dir = program_dir_of(g.folder, self.cfg)
        if program_missing(program_dir):
            return False, 0.0, "程序不存在"
        rule = rule_of(self.cfg, game_name)
        it = Game(
            key=g.name, name=g.name, folder=g.folder, target=rule_keyword(rule, g),
            extension=rule_ext(rule, g), success_message=g.success_message,
            program_dir=program_dir,
            program_exists=True,
        )
        done, match_ts, scanned, errs, methods, folder_exists = self._scan_game_window(
            it, rule, base_time, float(since_ts))
        file_target = str(rule.get("file_target") or "").strip()
        if errs and not done:
            detail = "；".join(errs)
        elif done:
            detail = g.success_message
        else:
            detail = describe_failure(
                it.target, it.extension, methods, file_target, scanned, folder_exists)
        return bool(done), float(match_ts if done else 0.0), detail

    # ---------- 异常监控（整树扫 on_error / screencap） ----------
    def scan_errors(self, games: List[Game]) -> Dict[str, Set[str]]:
        found: Dict[str, Set[str]] = {}
        if not error_check_enabled(self.cfg):
            return found
        target_set = set(get_target_folders(self.cfg))
        if not target_set:
            return found
        folder_map = get_folder_map(self.cfg)
        by_name = {g.name: g for g in games}
        # 按游戏单独关掉的：目录扫到了也不写进统计 / 不挂异常徽章 / 不清无错天数
        disabled = {g.name for g in games
                    if not game_error_check_enabled(self.cfg, g.name)}
        excludes = get_scan_excludes(self.cfg)
        roots = [d for d in get_scan_dirs(self.cfg) if os.path.isdir(d)]
        depth = get_scan_depth(self.cfg)
        scope = error_alert_scope(self.cfg)
        day_start = day_start_ts(self._check_date if self._check_date > 0 else time.time())
        for root in roots:
            if self.cancel.is_set():
                break
            base = len(os.path.normpath(root).split(os.sep))
            for dirpath, dirnames, _ in os.walk(root):
                if self.cancel.is_set():
                    break
                # 被排除的子目录整棵跳过
                dirnames[:] = [d for d in dirnames
                               if not is_excluded_dir(os.path.join(dirpath, d), excludes)]
                # 扫描深度：设置页里调了必须真的生效，否则预览说「只看 2 层」、
                # 实际跑检查却把整棵树扫一遍（大目录下每轮都白扫）
                if depth and len(os.path.normpath(dirpath).split(os.sep)) - base >= depth:
                    dirnames[:] = []
                hits = [d for d in dirnames if d in target_set]
                if not hits:
                    continue
                # v1.10.33：「仅当天产生的」只保留创建时间落在今天的异常目录
                # （历史遗留目录不再提示、不挂徽章、不清零无错天数）
                if scope == "today":
                    hits = [d for d in hits
                            if _path_created_since(os.path.join(dirpath, d), day_start)]
                    if not hits:
                        continue
                display = self._resolve_game_name(
                    dirpath, folder_map, by_name, scan_roots=roots,
                    excludes=excludes)
                if (not display or display in set(get_excluded(self.cfg))
                        or display in disabled):
                    continue                    # 认不出 / 被排除 / 单独关掉 onerror 的，都不写进统计
                bucket = found.setdefault(display, set())
                for t in hits:
                    bucket.add(t)
                # 扫描目录内的游戏条目直接标记，列表行能立刻看到
                it = by_name.get(display)
                if it is not None:
                    it.error_flags |= set(hits)
        return found

    @staticmethod
    def _resolve_game_name(dirpath: str, folder_map: dict, by_name: dict,
                           scan_roots=None, excludes=None) -> str:
        """沿目录树往上找能对应到已知游戏的一层。

        异常目录可能嵌在 debug/ 之类的子目录里，只取父目录名会凭空造出
        一个叫「debug」的游戏条目，污染通知和天数统计。

        匹配优先级（v1.7.32，修 H2）：
        1. 目录路径精确命中某款游戏的实际程序目录（program_dir / folder → 直接归属）。
           My-maawork\\MFAACookie 这类自定义游戏目录名没有映射关键词，以前会被
           上溯误挂到「明日方舟」（My-maawork 含子串 maa）；精确匹配保证异常归到
           游戏本身，不再连坐清零别的游戏的无错天数。
        2. 当前目录若是容器父层（My-maawork 这类，子目录里还装着独立游戏程序目录），
           不参与关键词映射，避免把容器里的零散异常记到错误游戏；真实游戏目录
           （Maa_bbb / BetterGI，子目录是内部组件而非游戏）照常参与映射。
        3. 文件夹名按映射解析成已知游戏（原有逻辑，兼容自动发现的程序目录）。
        """
        games = list(by_name.values())
        exact = []
        for g in games:
            for cand in (g.program_dir, g.folder):
                s = str(cand or "").strip()
                if s:
                    exact.append((os.path.normcase(os.path.normpath(s)), g.name))
        scan_roots = {os.path.normcase(os.path.normpath(d))
                      for d in (scan_roots or [])}
        excludes = excludes or []
        cur = os.path.normpath(dirpath)
        while True:
            name = os.path.basename(cur)
            cur_norm = os.path.normcase(os.path.normpath(cur))
            if name:
                for np_, gname in exact:
                    if np_ == cur_norm:
                        return gname
                # 容器父层跳过：只有真正「子目录里装着独立游戏」的目录才跳过映射
                # （My-maawork → 子目录 mfaa*/映射键）；Maa_bbb 子目录是
                # MaaAgentBinary/maafw（内部组件），不判定为容器，照常映射到崩坏三。
                if not _has_hit_subdir(cur, folder_map, excludes):
                    mapped = resolve_folder_name(name, folder_map)
                    if mapped in by_name:
                        return mapped
            par = os.path.dirname(cur)
            if par == cur:
                return ""
            cur = par

    def update_streaks(self, all_games: List[str], error_games: Set[str],
                       daily_failed: Set[str]) -> None:
        if not streak_check_enabled(self.cfg):
            return                     # 关掉后既不清零也不累加，状态文件原样保留
        today = self._today_key("date")   # H13：与判定同基准，跨午夜不漂移
        games_state = self.state.get("games")
        if not isinstance(games_state, dict):
            games_state = {}
            self.state["games"] = games_state
        last_dates = self.state.get("game_last_dates")
        if not isinstance(last_dates, dict):
            last_dates = {}
            self.state["game_last_dates"] = last_dates
        for game in all_games:
            if last_dates.get(game) == today:
                # 今天已计过，但本轮失败仍要把连续天数清零
                if game in error_games or game in daily_failed:
                    games_state[game] = 0
                continue
            if game in error_games or game in daily_failed:
                games_state[game] = 0
            else:
                games_state[game] = max(0, as_int(games_state.get(game, 0), 0)) + 1
            last_dates[game] = today
        self.state["last_run_date"] = today
        self.save_error_state(self.state)

    # ---------- 完整一轮检查 ----------
    def run_check(self, games: List[Game], on_item=None, on_progress=None) -> dict:
        """按原脚本流程跑一轮：日常检测 → 异常监控 → 存疑过滤 → 落盘。

        cancel 由调用方在启动 worker 前清理；这里再 clear 会把用户刚点下的
        「停止」一起抹掉（GUI 线程 set 与 worker 启动之间存在竞态）。
        """
        # 新一轮检查开始：先定格本轮「今天」基准（H13，v1.7.33）。
        # keyword_today / file_today / log_today / 无错天数都以它为今天——
        # 23:5x 启动、00:0x 才扫完的跨午夜轮，同一轮内始终按启动日判断，
        # 不会把刚写的日志判成「昨天」，无错天数也不会记到新的一天。
        self._check_date = time.time()
        # 清掉昨天的首页记号（已修复 / 手动状态），今天的保留。
        # expire_marks 只改内存 cfg，不落盘的话 config.json 里会一直残留昨天
        # 的失效记号（配置脏键膨胀，且同步配置时被带到新机器）。有变化就
        # 立即存：save_config 有进程内锁 + pid 临时文件，worker 线程调用安全。
        if expire_marks(self.cfg):
            save_config(self.cfg)
        # 清掉上一轮的错误徽章：scan_errors 对 error_flags 是 |= 累加、从不重置，
        # 不在这里清空的话，某游戏上一轮有 on_error、这轮目录已恢复正常时，
        # 首页红点会残留到重启为止（本轮 scan_errors 会重新累加真实的命中）。
        for it in games:
            it.error_flags.clear()
        total = len(games)
        failed: List[str] = []
        success: List[str] = []
        suspicious: Dict[str, int] = {}

        # 「程序不存在时自动移除」：自动化的程序目录找不到（程序被删 / 目录改名），
        # 说明这款已经没得跑了 —— 留在清单里只会每轮报红，直接从检查清单移除
        # （写进 check.removed_games，可在「判定规则 → 程序检查规则」页恢复）。
        # 但盘符整个没挂上 / 扫描根目录全打不开时绝不能删：那是环境问题，
        # 照着清单删一遍等于把用户的配置清空。这种情况一律跳过，只提示。
        prune = prune_missing_program(self.cfg)
        guard = missing_program_guard(self.cfg)
        self.pruned: List[str] = []
        self.skipped_missing: Dict[str, str] = {}
        # 根目录全缺时给一条提示（不再整轮判失败），帮忙定位盘符问题
        self.missing_root_reason = (
            guard + "（检查盘符或「扫描目录」）" if guard else "")
        self.missing_programs: Dict[str, str] = {}

        # 第三道护栏：一次性大面积缺失更像「扫描目录指错了」而不是「用户把程序都删了」。
        # 阈值（v1.7.32 收紧）：≥5 款**且** ≥2/3（约 67%）。旧值 ≥3/4（75%）在 20 款
        # 清单下 6 款缺失（30%）就会触发，目录结构调整时照单全删太危险；改 2/3 后
        # 20 款需 ≥14 款缺失才拦，中小清单（6~8 款）的 5 款绝对下限仍有效。
        considered = [it for it in games if not it.excluded]
        missing_cnt = sum(1 for it in considered if not it.program_exists)
        bulk_block = ""
        if prune and missing_cnt >= 5 and missing_cnt >= len(considered) * 2 / 3:
            bulk_block = (f"本轮 {missing_cnt}/{len(considered)} 款程序同时找不到，"
                          "疑似扫描目录或盘符配置有误")

        for i, it in enumerate(games):
            if self.cancel.is_set():
                break
            if it.excluded:
                continue                    # 排除的不扫描、不计入成败
            if not it.program_exists:
                name = it.name
                where = (it.program_dir or it.folder or "").strip()
                self.missing_programs[name] = where
                if prune and not guard and not bulk_block and _drive_alive(where):
                    self.pruned.append(name)
                    self._mark_missing_program(
                        it, note="已自动从检查清单移除，可在「程序检查规则」页恢复")
                else:
                    self.skipped_missing[name] = where
                    why = guard or bulk_block or f"盘符不可用 {where}"
                    self._mark_missing_program(it, note=f"本轮跳过未移除：{why}")
                if on_item:
                    on_item(it)
                if on_progress:
                    on_progress(i + 1, total, name)
                continue                    # 既不算完成也不算失败
            self.scan_item(it)
            if on_item:
                on_item(it)
            if on_progress:
                on_progress(i + 1, total, it.name)
            (success if it.daily == "done" else failed).append(it.name)
            # 存疑初筛：扫描目录内的程序参与，按各自阈值；总开关或分项开关关了就不判
            if (log_threshold_check_enabled(self.cfg) and it.is_maawork
                    and threshold_check_enabled(self.cfg, it.name)
                    and it.log_size > it.threshold_mb * 1024 * 1024):
                suspicious[it.name] = it.log_size

        if self.cancel.is_set():
            return {"cancelled": True}

        # 异常监控：扫 on_error / screencap，并把日常失败纳入无错天数清零
        error_scan_status = "completed"
        if not error_check_enabled(self.cfg):
            error_scan_status = "disabled"
            error_found = {}
        elif not get_target_folders(self.cfg):
            error_scan_status = "disabled"      # 没有要监控的目录，等同关闭
            error_found = {}
        else:
            error_found = self.scan_errors(games)
            if self.cancel.is_set():
                # 异常扫描被取消：绝不能拿半截结果更新无错天数 / 写日报
                return {"cancelled": True}
        folder_error_games = sorted(error_found.keys())
        excluded_disp = set(get_excluded(self.cfg))
        streak_names = self._streak_game_names(excluded_disp)
        self.update_streaks(streak_names, set(folder_error_games), set(failed))

        # 把最新无错天数写回条目
        streaks = self.state.get("games", {}) or {}
        if not isinstance(streaks, dict):
            streaks = {}
        for it in games:
            it.streak = max(0, as_int(streaks.get(it.name, it.streak), 0))

        # 存疑剔除：已在日常失败 / 错误捕获里出现过的不再重复报
        already = set(failed) | set(folder_error_games)
        for g in [g for g in suspicious if g in already]:
            suspicious.pop(g, None)
        for it in games:
            it.suspicious = it.name in suspicious

        self.save_daily_log(success, failed, suspicious)

        return {
            "cancelled": False,
            "success": success,
            "failed": failed,
            "suspicious": suspicious,
            "folder_errors": error_found,
            "error_scan_status": error_scan_status,
            # 程序不存在：pruned = 本轮已从清单移除；skipped_missing = 环境问题没敢删
            "pruned": list(self.pruned),
            "skipped_missing": dict(self.skipped_missing),
        }

    def _streak_game_names(self, excluded: Set[str]) -> List[str]:
        """无错天数统计的「游戏全集」：全部清单游戏（内置 + 自定义，去掉已移除），
        剔除被排除的。以前用 _maawork_dirs() 的「扫描结果」当全集，My-maawork
        下的 MFAA 游戏和其它非顶层映射游戏（如崩坏三）不参与统计，日期永远不推进。
        """
        names = [g.name for g in all_games(self.cfg) if g.name not in excluded]
        return sorted(set(names), key=str.lower)

    def _maawork_dirs(self) -> List[str]:
        """[已废弃，仅保留兼容外部脚本引用] 扫描根顶层的「自动化程序目录名」。

        v1.7.32 起无错天数统计改用 `_streak_game_names()`（all_games 全集），
        不再用本方法的扫描结果当全集（那是 H1 冻结的根因之一）。保留定义
        以免仓库外的回归脚本引用时报错，但**不要再用于任何统计口径**。
        """
        folder_map = get_folder_map(self.cfg)
        excludes = get_scan_excludes(self.cfg)
        cand: List[tuple] = []          # [(目录名, 完整路径)]
        for root in get_scan_dirs(self.cfg):
            try:
                for n in os.listdir(root):
                    p = os.path.join(root, n)
                    if os.path.isdir(p) and folder_keyword_hit(n, folder_map) \
                            and not is_excluded_dir(p, excludes) \
                            and n not in [c[0] for c in cand]:
                        cand.append((n, p))
            except Exception:
                continue
        # 容器目录（如 D:\Automate\My-maawork 下面装着 MFAAFGO 等）本身不是一款游戏，
        # 但 "my-maawork" 含子串 "maa"，会被当成「明日方舟」→ 列表里出现两条、
        # 无错天数打印两行。判据：子目录里还有命中项，就当成分组目录跳过。
        out: List[str] = []
        for n, p in cand:
            if _has_hit_subdir(p, folder_map, excludes):
                continue
            out.append(n)
        return out

    # ---------- 消息构建（与原脚本四条通知一致） ----------
    def sort_by_order(self, games: Iterable[str]) -> List[str]:
        order = {g.name: i for i, g in enumerate(all_games(self.cfg))}
        def key(g: str):
            return (0, order[g], g) if g in order else (1, 0, g)
        return sorted(set(games), key=key)

    def build_error_message(self, result: dict) -> str:
        error_found: Dict[str, Set[str]] = result["folder_errors"]
        games_state = self.state.get("games", {}) or {}
        excluded_disp = set(get_excluded(self.cfg))
        all_games = self._streak_game_names(excluded_disp)
        error_games = set(error_found.keys()) | set(result["failed"])
        lines: List[str] = []
        if error_found:
            lines.append("⚠️ 发现异常：")
            for game in self.sort_by_order(error_found.keys()):
                desc = [TARGET_DESC_MAP.get(t, t) for t in sorted(error_found[game])]
                lines.append(f"  {game}（{','.join(desc)}）")
        else:
            lines.append("✅ 未发现异常")
        normal = [g for g in all_games if g not in error_games]
        if normal and streak_check_enabled(self.cfg):
            lines += ["", "无错天数："]
            for game in self.sort_by_order(normal):
                lines.append(f"  {game}：{games_state.get(game, 0)}")
        return "\n".join(lines)

    def build_suspicious_message(self, suspicious: Dict[str, int]) -> str:
        if suspicious:
            return "⚠️ 存疑：" + "、".join(self.sort_by_order(suspicious.keys()))
        return "✅ 未发现存疑"

    def _missing_note_lines(self) -> List[str]:
        """程序不存在时的通知片段：只报没被移除的，已自动移除的静默。

        按用户设定，自动移除不再通知——清单变化本身可在「判定规则 →
        程序检查规则」页查到并恢复；这里只说没被移除的：关着开关是程序不存在
        提醒，开着却被留下是护栏拦下（盘符没挂上 / 根目录打不开），都要说清。
        """
        miss = self.missing_programs or {}
        if not miss:
            return []
        pruned_set = set(self.pruned or ())
        skipped = [g for g in self.sort_by_order(list(miss)) if g not in pruned_set]
        out: List[str] = []
        if skipped:
            if prune_missing_program(self.cfg):
                # 开关开着却没删：是环境护栏拦下的（盘符没挂上 / 根目录打不开 /
                # 大面积缺失），要说清为什么没删，免得用户以为被偷偷清掉了。
                out += ["", f"⚠️ 程序不存在（{len(skipped)} 个，本轮未移除；"
                            "盘符恢复后会继续检查）："]
            else:
                # 开关关着：按用户设定「不自动移除，但要通知程序不存在」，
                # 明确报出哪些程序找不到，而不是含糊地说「跳过」。
                out += ["", f"⚠️ 程序不存在（{len(skipped)} 个，已关闭自动移除，"
                            "未从清单移除）："]
            out += [f"  · {g} — {miss[g]}" for g in skipped]
        return out

    def build_daily_message(self, success: List[str], failed: List[str]) -> str:
        success = self.sort_by_order(success)
        failed = self.sort_by_order(failed)
        total = len(success) + len(failed)
        lines: List[str] = []
        if not failed:
            lines.append(f"✅ 所有游戏日常已完成！（共 {total} 款）")
            if self.missing_root_reason:
                # 全都「完成」也可能是根目录没扫到：这句必须带上，否则群里只看到一片绿
                lines.append("  " + self.missing_root_reason)
            lines.append("【已完成】")
            lines += [f"  ✓ {g}" for g in success]
            lines += self._missing_note_lines()
        else:
            miss = self.missing_programs or {}
            lines.append(f"❌ 失败游戏 {len(failed)} 个：")
            if self.missing_root_reason:
                lines.append("  " + self.missing_root_reason)
            lines += [f"  ✗ {g}" + ("（程序不存在）" if g in miss else "")
                      for g in failed]
            lines += self._missing_note_lines()
            if success:
                lines += ["", f"✅ 成功游戏 {len(success)} 个："]
                lines += [f"  ✓ {g}" for g in success]
        return "\n".join(lines)

    def build_summary_message(self, failed: List[str],
                              folder_error_games: List[str],
                              suspicious: Dict[str, int]) -> str:
        folder_error_games = self.sort_by_order(folder_error_games)
        failed = self.sort_by_order(failed)
        lines: List[str] = []
        if folder_error_games:
            lines.append(f"⚠️ 发现异常（{len(folder_error_games)} 个）：")
            lines += [f"  ✗ {g}" for g in folder_error_games]
        else:
            lines.append("✅ 未发现异常")
        lines.append("")
        if failed:
            miss = self.missing_programs or {}
            lines.append(f"❌ 日常未完成（{len(failed)} 个）：")
            if self.missing_root_reason:
                lines.append("  " + self.missing_root_reason)
            lines += [f"  ✗ {g}" + ("（程序不存在）" if g in miss else "")
                      for g in failed]
        else:
            lines.append("✅ 所有游戏日常已完成")
        lines += self._missing_note_lines()
        lines.append("")
        if suspicious:
            lines.append("⚠️ 存疑：" + "、".join(self.sort_by_order(suspicious.keys())))
        else:
            lines.append("✅ 无存疑")
        return "\n".join(lines)

    # ---------- 自定义推送模板用的动态清单 ----------
    def _error_fragments(self, result: dict) -> dict:
        msg = self.build_error_message(result)
        # 拆成「异常清单」与「无错天数」两段（保持默认文案时整段即 {异常}）
        if "\n无错天数：\n" in msg:
            head, tail = msg.split("\n无错天数：\n", 1)
            return {"异常": head, "无错天数": "无错天数：\n" + tail}
        return {"异常": msg, "无错天数": ""}

    def _suspicious_fragments(self, result: dict) -> dict:
        return {"存疑": self.build_suspicious_message(result["suspicious"])}

    def _daily_fragments(self, result: dict) -> dict:
        success = self.sort_by_order(result["success"])
        failed = self.sort_by_order(result["failed"])
        if not failed:
            return {"失败": "", "成功": self.build_daily_message(success, failed)}
        head = f"❌ 失败游戏 {len(failed)} 个："
        fail_block = "\n".join([head] + [f"  ✗ {g}" for g in failed])
        if success:
            ok_block = ("✅ 成功游戏 %d 个：" % len(success) + "\n" +
                        "\n".join(f"  ✓ {g}" for g in success))
        else:
            ok_block = ""
        return {"失败": fail_block, "成功": ok_block}

    def _summary_fragments(self, result: dict) -> dict:
        folder_errors = list(result["folder_errors"].keys())
        # 复用内置文案的结构，再按空行切成三块
        msg = self.build_summary_message(result["failed"], folder_errors,
                                         result["suspicious"])
        blocks = msg.split("\n\n")
        blocks += [""] * (3 - len(blocks))
        return {"异常": blocks[0], "日常": blocks[1], "存疑": blocks[2]}

    def _render_notify(self, key: str, fragments: dict, builtin: str) -> str:
        tpls = get_notify_templates(self.cfg)
        tpl = tpls.get(key, DEFAULT_NOTIFY_TEMPLATES.get(key, ""))
        if not tpl or tpl == DEFAULT_NOTIFY_TEMPLATES.get(key):
            return builtin                      # 未自定义：完全保持旧行为
        return render_notify_template(tpl, fragments)

    def build_all_messages(self, result: dict) -> List[Tuple[str, str]]:
        """四条钉钉通知：异常监控 / 存疑提醒 / 日常检测 / 日常汇总。

        设置页自定义模板只替换正文结构，动态清单仍由内置逻辑生成，避免用户
        改坏数据；未自定义的四条与旧版逐字一致。
        """
        return [
            ("异常监控", self._render_notify(
                "error", self._error_fragments(result),
                self.build_error_message(result))),
            ("存疑提醒", self._render_notify(
                "suspicious", self._suspicious_fragments(result),
                self.build_suspicious_message(result["suspicious"]))),
            ("日常检测", self._render_notify(
                "daily", self._daily_fragments(result),
                self.build_daily_message(result["success"], result["failed"]))),
            ("日常汇总", self._render_notify(
                "summary", self._summary_fragments(result),
                self.build_summary_message(result["failed"],
                                           list(result["folder_errors"].keys()),
                                           result["suspicious"]))),
        ]

    # ---------- 钉钉 ----------
    @staticmethod
    def send_dingtalk(cfg: dict, content: str) -> Tuple[bool, str]:
        ding = cfg.get("dingtalk") or {}
        webhook = (ding.get("webhook") or "").strip()
        secret = (ding.get("secret") or "").strip()
        if not webhook:
            return False, "未配置 Webhook"
        if not webhook.lower().startswith("https://"):
            return False, "仅支持 https:// 的 Webhook（http 会明文泄露 access_token）"
        try:
            if secret:
                ts = str(round(time.time() * 1000))
                # sign 必须是「未编码」的 base64 原文：下面 urlencode 会编码一次。
                # 早期这里先 quote_plus 再 urlencode，等于编了两次（+ → %2B → %252B），
                # 钉钉只解一次，拿到的是 %2B 字面量 → 必然 310000 sign not match。
                sign = base64.b64encode(
                    hmac.new(secret.encode("utf-8"),
                             f"{ts}\n{secret}".encode("utf-8"),
                             hashlib.sha256).digest()).decode("ascii")
                # 用 urlparse 正确合并 query：先移除旧 timestamp/sign，再追加，避免重复参数/fragment 错位
                parts = urllib.parse.urlsplit(webhook)
                q = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
                q = [(k, v) for k, v in q if k not in ("timestamp", "sign")]
                q += [("timestamp", ts), ("sign", sign)]
                url = urllib.parse.urlunsplit(
                    (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(q), ""))
            else:
                url = webhook
            msg = {"msgtype": "text", "text": {"content": content}}
            req = urllib.request.Request(
                url, data=json.dumps(msg).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            # 直连优先：系统代理配置损坏 / 代理进程失效时，urlopen 默认走代理会
            # 必挂（通知是每天一条的推送，挂一次就整日丢失）。
            # HTTPError（4xx/5xx）表示服务器已响应，重试代理无意义，原样抛出；
            # 只有网络层失败（连接拒绝 / 超时 / DNS）才改用系统代理兜底一次。
            try:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}))
                try:
                    with opener.open(req, timeout=10) as resp:
                        body = resp.read(64 * 1024).decode(
                            "utf-8", errors="replace")
                except urllib.error.HTTPError:
                    raise               # 服务器已响应：不重试
                except Exception:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        body = resp.read(64 * 1024).decode(
                            "utf-8", errors="replace")
            except urllib.error.HTTPError as e:
                raise
            try:
                data = json.loads(body)
                ok = int(data.get("errcode", -1)) == 0
                detail = str(data.get("errmsg") or body)
            except Exception:
                ok, detail = False, body
            return ok, ("发送成功" if ok else detail)
        except urllib.error.HTTPError as e:
            try:
                detail = e.read(64 * 1024).decode("utf-8", errors="replace")
            except Exception:
                detail = "无响应体"
            return False, f"HTTP {e.code}: {detail}"
        except Exception as e:
            return False, str(e)

