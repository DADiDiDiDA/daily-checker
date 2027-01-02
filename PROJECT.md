# 日常检查器（DailyChecker）· AI 接手须知与项目地图

> 面向接手本项目的 AI / 新维护者。目标：5 分钟内建立系统模型、知道哪些约束不能破、改完怎么验证。
> 用户视角见 [README.md](README.md)，版本变更见 [update.md](update.md)。
> 代码事实核对基线：`core.py:29 APP_VERSION = "1.10.58"`。
> 正文 §1–§9 为当前事实（权威）；文末「附录」保留原《PROJECT.md》全文与逐版本补记，
> 章节编号沿用原版。附录与正文冲突时以正文与代码为准。

---

## 1. 30 秒看懂

| 问题 | 答案 |
| --- | --- |
| 解决什么 | 扫描本机**自动化程序**（MAA / BetterGI / March7thAssistant 等）写出的日志，判定内置 20 款 + 自定义游戏的「今日日常」是否完成；额外监控 `on_error` / `screencap` 异常目录、`debug` 日志体积、连续无错天数；GUI / 托盘 / 定时 / 钉钉通知 / 命令行一次性检查；「自动化」分类下的「队列执行」按刷新时间筛出可执行项，前台/后台标签配对调度并发执行，失败自动重跑 |
| 不做什么 | 不读游戏客户端日志、不联网查游戏账号、不自动执行游戏操作、不修复异常、**不更新任何程序**（那是姊妹项目 automate-updater 的职责）；队列只执行用户在「队列执行」页显式添加的任务。**v1.10.38 起脚本链模块已彻底移除**（原 `chain_editor.py` / `chain_relay.py` / `chain_window.py` / `relay_dialog.py` 已删除；`automation.chains` 仅余少量历史兼容读取，部署配置已清除该字段） |
| 入口在哪 | 应用入口 `app.py` `MainWindow`、`main()`；纯逻辑引擎 `core.py` `Engine`（含 `scan_cycle` / `match_game_name` / `match_game_by_path` / `_keyword_hit_valid` / `DAILY_REFRESH_TIMES`）；自动化引擎 `automation.py`（纯标准库，程序库 CRUD / 参数探测 / 通知模板 / `_ChainLogger`）；队列引擎 `queue_engine.py`（纯标准库，`QueueRunner` / 标签模型 / 周期日志判定 `check_queue_cycles` + `build_execution_plan` / `judge_executable` 兜底 / 程序库引用解析 `resolve_program_ref` / 调度模拟 `simulate_schedule` / v1.10.53 智能看护）；系统探针 `sysprobe.py`（纯标准库 ctypes：会话状态 / 前台窗口 / 可见窗口 / ACE 残留 / 截屏）；页面 `pages.py` + `automation_page.py` + `programs_page.py` + `automation_log_page.py` + `queue_page.py`；执行窗口 `queue_window.py`；弹窗 `queue_page.PowerActionDialog`；Python 编辑器 `py_editor.py`；托盘 `tray.py`；自启 `autostart.py`（管理员计划任务 `DailyChecker` 为主、兼容旧注册表值名 `DailyChecker`） |
| 一轮检查 | `MainWindow.start_check()` → `CheckWorker` → `core.Engine.run_check()` → `expire_marks()` → `collect()` → 逐款 `_candidate_folders()` / `_files_of()` / `_match_method()`（关键字命中经 `_keyword_hit_valid()` 过滤 MFAA 0 秒假完成）→ `scan_errors()` → `update_streaks()` → `save_error_state()` / `save_daily_log()` → `build_all_messages()` → 通知；检查完成后 `page_programs.refresh_program_records()` 同步程序库状态 |
| 核心约定 | 所有业务判定集中在 `core.py`，**不要在 UI 里复制一份**；`core.py` 只依赖标准库、不 import PySide6；程序库日常状态与游戏列表同源（复用 `GameRow` 判定字段）；与 automate-updater 共用同源 UI 框架（`app.py` 前 ~110 行、`theme.py`、`backdrop.py`、`widgets.py`），修通用控件坑时评估同步 |

## 2. 系统模型

**依赖方向（单向，不要反向 import）**：

```
app.py ──> pages.py ──> widgets.py ──> theme.py
   │             │                └──> backdrop.py
   ├──> automation_page.py ──> pages.py / widgets.py / theme.py
   │             └──> automation.py ──> core.py（仅 config_dir / save_config / open_in_explorer）
   ├──> programs_page.py ──> automation_page.py（ProgramRow / 对话框）/ widgets.py
   │             └──> GameRow（widgets）+ games_provider（由 app 注入 self.games）
   ├──> automation_log_page.py ──> theme.py
   ├──> queue_page.py / queue_window.py ──> pages.py（ThemedDialog）/ widgets.py / theme.py
   │             └──> queue_engine.py ──> core.py（config_dir / cache_dir / save_config / open_in_explorer）
   ├──> py_editor.py ──> automation_page.py（_ConfirmDialog）/ theme.py
   └──> core.py（纯标准库，不认识任何 Qt 类） <── pages.py 也直接调用
```

`app.py` 当前有 3 个 `QThread` worker：`CheckWorker`、`NotifyWorker`、`TestDingWorker`；另有 `QueueWorker`（队列执行，事件/日志经信号回主线程）。通过 `Signal` 回主线程（Qt 槽异常被吞，靠 `_excepthook` 写 `crash.log`）。`pages.py` / `automation_page.py` / `programs_page.py` / `queue_page.py` 通过行级 signal 把用户操作冒泡给 `MainWindow`，页面间不互相持有引用（`programs_page.py` 的游戏列表状态由 `app.py` 注入 `games_provider`）。

**单实例 IPC（v1.10.36）**：`app.py` 的 IPC 键由 `core.APP_ID + ".single." + sha1(normcase(abspath(config_dir())))[:10]` 生成，按配置目录哈希隔离；源码调试实例与部署实例互不抢占通道，计划任务可被正确转发到部署实例。消息结构 `{show, hidden, cli, req_id, wait}`；带 `--check`/`--notify` 的触发进程登记 `win._cli_waiters`，由 `_complete_cli_round()` 回执；忙时 CLI 检查入 `_cli_queue`、通知入 `_cli_notify_queue`，先补队列再回执；`--quit-after` 强制生效。

**检查与判定数据流**：

```
扫描根目录 scan_dirs（depth + excludes）
  ├─ collect()：内置 20 款 + custom_games，剔除 excluded / removed_games；program_dir_of() 保证指向自动化程序根目录
  ├─ rule_id_for()：rule_map[name] → default_rule → 旧版 methods 推断 → DEFAULT_RULE_MAP
  ├─ _candidate_folders()：高级规则用 rule_scan_folders() 直接定目录；否则 logs/log/debug/.log 顶层
  ├─ _files_of() + _match_method()：3 种方式任一命中即 daily="done"；双空后缀回退 ".log"
  │    └─ _keyword_hit_valid()：过滤 MFAA 0 秒假完成（命中行及后 2 行含 "用时 0h 0m 0s"，
  │      或同执行段内 "初始化控制器失败" / "初始化控制器时发生错误"）
  ├─ scan_errors()：找 on_error/screencap → _resolve_game_name()（程序目录精确优先 → 容器判定 → 关键词映射最长匹配）→ game_error_check_enabled() 过滤
  └─ update_streaks()：全集 = _streak_game_names()（all_games 剔除排除项/已移除），按自然日更新连续无错天数
        ↓
  save_error_state() / save_daily_log() / build_all_messages() → plan_notify() → NotifyWorker / 系统通知
        ↓
  page_programs.refresh_program_records()：程序库卡片同源刷新
```

**程序库数据流（v1.10.38 状态同源）**：

```
config.json[automation.programs]（[{name,path,args,type,interpreter,game_process}]，按名称唯一）
  ├─> ProgramsPage（搜索 / 类型筛选 / 卡片列表 ProgramRow / 展开态）
  │     ├─ 手动添加 / 编辑：_ProgramDialog（重名与空路径校验、type_of_path、detect_args_for 自动填参）
  │     ├─ 从游戏列表导入：automation.importable_games(cfg) → GameInfo(name, folder, exe)
  │     │   probe_main_exe 猜主 exe；_ProgImportDialog 每页 10 行分页、勾选跨页保留、全选当前页
  │     └─ 删除程序：无脚本链引用需要清理
  ├─> 状态同源：app.page_programs.games_provider = lambda: self.games
  │     └─ ProgramsPage._game_map() 按名称索引 GameRow；ProgramRow.set_records(..., game=...)
  │        直接复用 GameRow._failed() / game.error_flags / game.state / game.streak
  │        日常检查与逐项检查完成后立即 refresh_program_records()
  └─> launch_program()：经 build_program_cmd() + split_args() 单独启动（不经过队列调度）
```

**队列执行数据流（v1.9.0，v1.10.26 起按刷新周期日志判定）**：

```
config.json[queue]（标签 + 手动列表 + settings）
  └─> QueuePage（卡片列表 / QueueItemDialog / ManualRunDialog / TagManagerDialog / GlobalSettingsDialog）
        ├─ reload()：按日常检查结果给卡片左侧三态着色（未完成红 / 可执行蓝 / 已执行绿），
        │   默认排序 combo_sort = "exec_first"（可执行置顶），首次手动上下移自动切自定义顺序
        └─> MainWindow.start_queue() / _advance_cli_sequence()（CLI --run-queue）
              ├─ _queue_settings()：手动执行时叠加 _queue_manual_retry（本次会话 max_retries / retry_delay_sec）
              ├─ _refresh_queue_cycle_meta() → qe.check_queue_cycles(cfg, now)：
              │     每任务按 item_refresh_time()（单程序覆盖 → core.DAILY_REFRESH_TIMES → 全局默认）取最近刷新点 rp，
              │     用 core.match_game_name（同名 → 路径/文件夹关键词映射兜底）对应检查项目，
              │     Engine.scan_cycle 扫描 [rp, now] 日志 → {item_id: {source: log|state, match_ts, rp, game}}
              ├─ qe.build_execution_plan(cycle_meta=..., manual=(trigger=="manual"))：
              │     本周期日志已完成跳过；未完成且未执行过 → 执行；已执行过 → 非手动跳过、手动重跑；
              │     force_ids → 自动重跑；source=state 退回 judge_executable 兜底；
              │     item_sched_kind 归类 fg/bg/solo，tag_ids AND 筛选 → entries
              └─ QueueWorker(QThread) ──> qe.QueueRunner.run()
                    ├─ 槽位循环：并发 ≤ settings.concurrency（默认2）、前台 ≤1；
                    │   优先 1后台+1前台，后台启动后 gate_until = now + bg_delay_sec 门控
                    ├─ spawn（Popen 不隐藏窗口，任务弹自己的窗口）；结束判定按 finish_mode
                    ├─ 超时（单任务覆盖或默认30min）→ kill_tree（taskkill /F /T）→ timeout 失败
                    ├─ 龙息神迹任务：WeGame 登录窗口持续 20 秒 → 强杀脚本/游戏，
                    │   任务记失败、no_retry=True（不自动重跑、不参与日志检查自动重跑）
                    ├─ 失败：last_failure + fail_count+1；attempt-1 < max_retries → 队尾重跑
                    ├─ 停止：运行中强杀记失败；未执行标 failed 不写持久字段；不自动重跑
                    └─ 每次状态翻转：queue_state.json 原子写（含 last_run 全量条目）
                        + queue_logs/queue-日期.log 逐行 + emit 事件（run_start/entry/run_done）
                          entry 终态 → GUI 线程发「队列执行已完成」通知（带已执行/总数）
                          → SingleCheckWorker 按刷新点单查对应程序日志，命中完成发「程序日常已完成」
```

**队列会话状态机（v1.10.25–v1.10.27）**：启动前无可执行但当天还有刷新点 → `_queue_waiting` 等待态（到点 `_queue_resume_from_wait` 重新核对周期日志）；无任务可跑且无等待点 → 提示不启动。一轮结束后 `_queue_after_round`：强制暂停待处理 → `auto_rerun` 静默全量检查（post_check，不重复发日常通知）→ `_queue_post_check_done` 按最新 `check_queue_cycles` + `auto_rerun_item_ids_cycle` 找本轮已执行仍未完成项，按 `auto_rerun_cycle != 当前周期键`（每任务每周期最多 1 次）强制重跑 → `final_check` 仅刷新一次日常检查 → `_finalize_queue_session`（收尾 / CLI 回执 / 自动退出 / 强制暂停动作）。运行中每 30s `_hot_add_from_plan` 重估热加入，周期日志缓存 60s 过期（v1.10.27）。定时强制暂停 `_on_force_pause_tick`（每秒）→ `_trigger_force_pause` 强停并清理 → `_force_pause_after_stop`（stop/exit 直接执行；reboot/shutdown/sleep 弹 `queue_page.PowerActionDialog` 可取消倒计时）。

**日期基准（v1.7.33）**：`Engine._check_date` 在 `run_check()` 开头定格本轮「今天」，`_today_key()` 统一供 `keyword_today` / `file_today` / `log_today` / `update_streaks()` 使用；单款重扫在基准未设时按当前时刻兜底。

## 3. 模块职责表

| 文件 | 层 | 职责 / 关键入口 |
| --- | --- | --- |
| `core.py` | 纯逻辑 | `BUILTIN_RULES`（6 条）/ `DAILY_GAMES`（20 款）/ `DAILY_REFRESH_TIMES`（49 键含别名，常见二游日常刷新时间默认表）/ `DEFAULT_RULE_MAP` / `DAILY_GAMES` 终末地规则 `r_endfield`（关键词 `Tasker.Task.Succeeded] [details={"entry":"DailyRewardStart"`）；规则库 CRUD `rule_id_for()`、`rule_ext()`、`rule_is_advanced()`、`rule_scan_folders()`；路径与配置 `config_dir()`、`config_path()`、`load_config()`、`_sanitize_check_cfg()`、`save_config()`、`cleanup_runtime()`（7 天）；推送状态 `plan_notify()`、`load_notify_state()`、`mark_notified()`；`Engine`：`run_check()`、`scan_item()`、`scan_errors()`、`_resolve_game_name()`、`update_streaks()`、`_streak_game_names()`、`_today_key()`、`_keyword_hit_valid()`、`game_daily_refresh_time()`；判定口径 `effective_failed()`、`home_attention_visible()`、`expire_marks()`、`game_error_check_enabled()`、`prune_missing_program()`、`missing_program_guard()`、`_has_hit_subdir()` |
| `app.py` | 应用 | `CheckWorker` / `NotifyWorker` / `TestDingWorker` / `QueueWorker` / `SingleCheckWorker`；`MainWindow`（`AUTO_SUB_KEYS = ("programs", "queue", "logs")`、`PAGE_INDEX` 0..8、`_apply_theme()`、`_apply_schedule()`、`_on_schedule_tick()`、`start_queue()` / `stop_queue()`、`_queue_settings()` / `_queue_manual_retry`、`_ensure_queue_window()`、`_on_queue_done()`、`start_check()`、`_on_check_finished()`、`_shutdown()`、`_complete_cli_round()`）；`page_programs.games_provider = lambda: self.games`；单实例 IPC 按配置目录哈希隔离；`parse_cli()`（保序解析，已移除全部链参数）、`main()`、`_excepthook` |
| `shortcut.py` | 纯逻辑 | Windows `.lnk` 快捷方式解析（v1.10.43，纯标准库 ctypes）：`resolve_shortcut(path)` 调 `IShellLinkW` + `IPersistFile` 取目标路径，非 `.lnk` 原样返回、失败返回 `None`；`os_path()` 绝对化。供 `automation.build_program_cmd()` / `launch_program()` 与 `queue_engine._default_spawn()` 使用 |
| `automation.py` | 纯逻辑 | 程序库与运行日志（只依赖标准库 + `core`）：`TYPE_CHOICES = ("exe", "python", "bat")` / `TYPE_DESC`、`split_args()`（去成对引号，供 `build_program_cmd()` 与 `queue_engine` 同类函数使用）、`build_program_cmd()`、`launch_program()`、`get_programs()`（同名留最后/丢脏条目）、`upsert_program()`、`delete_program()`、`type_of_path()`、`GameInfo`、`importable_games()`、`probe_main_exe()`、`sync_program_from_queue()`、`is_emulator_process()` / `EMULATOR_PROC_PATTERNS`、`infer_game_processes()`、`backfill_game_processes()`、`retag_queue_items()`、`infer_refresh_times()`（**仅以官方默认表为基准补充表外程序**，避免历史等待时刻覆盖官方刷新点）、`detect_args_for(path)`（MFAAvalonia / MFW / BetterGI / March7th / 一条龙）；通知 `NOTIFY_TIMINGS` / `NOTIFY_DING_SOURCES` / `DEFAULT_NOTIFY_TEMPLATE` / `render_summary_notify_text()` / `render_step_notify_text()` / `render_queue_notify_text()` / `notify_dingtalk_creds()` / `AutoNotifySender`；`_ChainLogger`（运行日志器，名称沿用历史）写 `config/automation_logs/auto-日期.log`，`LOG_KEEP_DAYS = 7`、`cleanup()` |
| `notify_templates.py` | 纯逻辑 | 推送通知模板统一入口（v1.10.50）：`SPECS`（8 条模板的读写 / 占位符 / 预览）、`all_templates()` / `save_all()` / `save_value()` / `preview()`；供设置页「编辑推送信息」使用，不依赖 PySide6 |
| `automation_page.py` | 页面 | 程序库页面共用组件：`_SectionCard` / `_Badge` / `_IconBtn` / `_EmptyState` / `_field` / `_btn` / `_restyle_btn` / `_line_edit` / `_restyle_log_box` / `_restyle_auto_ui` / `_ConfirmDialog`；`ProgramRow`（`__init__(..., game=None)` / `set_records(..., game=None)`，与游戏列表状态同源，含 `error_lbl` 异常文件夹标签）、`_ProgramDialog`（`btn_auto_args` 自动读取启动参数）、`_ProgImportDialog`；`_restyle_auto_ui()` 主题切换统一重刷 |
| `programs_page.py` | 页面 | `ProgramsPage`（「自动化 → 程序库」页）：`games_provider` 由 `app` 注入、`_game_map()` 按名称索引 `GameRow`、`_merged_runs()` 仅合并队列运行记录（`queue_engine.last_queue_run_records()`）、`showEvent` 与 `refresh_program_records()` 同源刷新、`_prog_add` / `_prog_edit` / `_prog_delete` / `_prog_import` / `_prog_launch`；信号 `config_changed` / `toast_msg` / `open_logs_requested` |
| `automation_log_page.py` | 页面 | `AutomationLogPage`（「自动化 → 运行日志」页）：`reload_files()` 扫描 `auto-YYYY-MM-DD.log` 按日期倒序、显示行数与「今天」标记、`_on_file_picked()` / `_load_file()` 最多 `_MAX_LINES=4000` 行、`load_tail()` 启动加载尾部 500 行、`append_log()` 实时追加、关键字过滤、仅看错误 `_ERROR_WORDS`、打开日志目录；信号 `file_selected` |
| `queue_engine.py`；v1.10.44 起子进程输出重定向到 `tempfile.mkstemp(prefix="dc_task_")` 临时文件，失败 / 超时 / 停止经 `read_output_tail(proc)` 保留末尾 `TAIL_LINES=20` 行（`TAIL_CHARS=2000`、先 UTF-8 后 GBK），写进 `item_state.last_output_tail` 与日志，进程结束后 `cleanup_output_tail(proc)` 关闭并删除；成功任务清旧 tail；`Popen` 抛异常同样清理不泄漏 | 纯逻辑 | 队列执行引擎（只依赖标准库 + `core`）：`LOG_KEEP_DAYS = 7`；配置清洗 `sanitize_queue()` / `queue_cfg()`；标签模型 `add_tag()` / `rename_tag()` / `change_tag_kind()` / `delete_tag()` / `validate_item_tags()` / `item_sched_kind()`（三分类：normal→fg / bg / exclusive→solo；内置 `tag_solo`「单独运行」锁死）；队列项 CRUD `add_item()` / `update_item()` / `delete_item()` / `move_item()`；程序库引用 `resolve_program_ref()` / `items_referencing_program()` / `rename_program_ref()`；`item_refresh_time()`（单程序覆盖 → `core.game_daily_refresh_time()` → 全局默认）；周期日志判定 `check_queue_cycles()` / `check_item_cycle()` / `cycle_key()` / `describe_item_status()` / `auto_rerun_item_ids_cycle()` / `next_refresh_point()` / `refresh_wait_candidates(...)` / `due_pause_rules()` + `pause_fire_key()`；`build_execution_plan(..., cycle_meta=None, manual=False)`；`judge_executable()` 兜底 / `latest_refresh_point()`；`simulate_schedule()`；状态 `load_queue_state()` / `save_queue_state()` / `item_state()`；日志 `_QueueLogger.write()`；调度器 `QueueRunner`（并发配对 / 前后台门控 / 独占 / 同设备串行 / 结束判定 / 重跑 / 停止 / 多开号定位与精确关停 / WeGame 登录检测 20 秒终止龙息神迹任务）；v1.10.53 智能看护：失败输出早判 `scan_fail_output()` / `_probe_output()`（强/软标记 + 宽限期，强标记覆盖 `_reap()` 的完成判定）、静默看门狗（仅对产出过输出的任务）、自适应超时 `_effective_timeout_min()`（`durations` 2×P90，手动 `timeout_custom` 优先）、现场取证 `capture_failshot()` / `_write_forensics()`、`ForegroundResult` + 守卫状态机降噪、`_check_session()`、`_ace_before_fg()` / `_ace_after_task()`、`_emu_preflight()` / `_cleanup_dirty_emu()` 与 `emu_dirty`、`set_stop_reason()`；v1.10.54 执行守护：主循环单拍异常隔离 + 连续异常熔断 `MAIN_LOOP_ERROR_LIMIT=20`、`_reap_one()`/`_recover_reap_failure()`、`_try_start()`、`_forensics_async()`、`_default_spawn()` 启动错误细化 |
| `sysprobe.py` | 纯逻辑 | 系统探针（v1.10.53，纯标准库 ctypes + 可选 Pillow）：`session_state()`（WTSConnectState + OpenInputDesktop，锁屏/断开会话）、`foreground_info()`、`window_list(limit)`、`ace_state()` / `ace_stop()`（仅认两个 ACE 服务与 `ACE-CORE*` 驱动，普通权限失败返回 still_running）、`capture_screen(path)`（PIL ImageGrab，缺库返回原因）；测试可经 `queue_engine._session_probe()` 等薄封装替换 |
| `queue_page.py` | 页面 | `QueuePage`（「自动化 → 队列执行」页）：`_TagBadge`（前台蓝 / 后台紫 `p.tag_bg` / 单独运行橙）、`QueueItemCard`（左侧三态色条：已执行绿 / 可执行蓝 / 未完成红；删除「库xx」标签；「▶ 单独运行」按钮 `run_requested`）、`ManualRunDialog`（本次会话 `max_retries` / `retry_delay_sec`）、`combo_sort` 可执行优先 / 自定义顺序 + `_display_order`、`QueueItemDialog`、`_ProgPickDialog`、`_ProgImportQueueDialog`、`_PlanPreviewDialog`、`TagManagerDialog`、`GlobalSettingsDialog`、`_Progress`、`PowerActionDialog`、标签筛选 AND 联动执行；信号 `config_changed` / `run_requested` / `stop_requested` |
| `queue_window.py` | 窗口 | `QueueExecWindow`：独立执行窗口，`SlotCard` 左侧状态色条（运行蓝 / 完成绿 / 失败红 / 待执行灰）、顶栏/槽位/待执行/完成/日志分区层次与边距加大、`btn_stop` 最小宽度防截断、`KIND_TEXT` 含 solo、状态徽标、已运行时长、调度日志框、`load_last_run()` 中断态归一、「显示已完成」开关、运行中关窗确认、`refresh_theme()`；信号 `stop_requested` / `closed` |
| `py_editor.py` | 窗口 | `PyEditorWindow`：独立非模态脚本编辑器，Consolas 等宽 + `_Editor` 行号栏、Ctrl+S 保存、未保存关窗确认、重新读取、utf-8-sig → utf-8 → gbk 回退与 utf-8 写回、`open_py_editor(path)` 单例；程序库 / 队列任务编辑对话框在 .py/.pyw 时显示「✎ 编辑」入口 |
| `pages.py` | 页面 | `DashboardView`（总览，含「最近检查历史」卡）、`GameListView` / `GamesPage`、`RulesView` / `GameRulesView` / `FolderMapView`、`SettingsPage`、`retint_subtree()`、全部 `ThemedDialog` |
| `widgets.py` | 控件 | 与 automate-updater 同源：`NavButton` / `Card` / `Badge` / `Chip` / `GameRow`（`_failed()` / `error_flags` / `state` / `streak` 供程序库同源复用）/ `StatTile` / `Toast` / `ToggleSwitch` / `ThemedCombo` / `NumberStepper` / `WrapLabel` / `ElideLabel` / `SuffixMultiSelect` |
| `history.py` | 纯逻辑 | 日常检查结果历史：`record(result, elapsed)` 原子写 `config/check_history.json`（最多 `MAX_RUNS=60`）、`load()`、`recent(n)`、`latest_by_game()`、`fmt_elapsed()`；v1.10.44 起新增导出：`CSV_HEADER`、`_row_of(r)`（状态取「异常 > 未完成 > 存疑 > 全部完成」最高优先级）、`export_rows()`（新的在前）、`export_csv(path)`（UTF-8 带 BOM）、`export_text(path)`、`export_to(path)`（`.txt` → 文本，其余补 `.csv`；空路径抛 `ValueError`）；只用于展示，不参与检查判定 |
| `theme.py` / `backdrop.py` | 主题 / 背景 | 3 套皮肤 × 明暗（6 套调色板）；`Palette` 含 `tag_bg`（后台标签紫色：浅色 `#A78BFA`、深色 `#7C5CDF`）；`THEME` 单例；`tint()` / `flat()` / `scoped()` / `qc()` / `card_color()`；玻璃背景实时取景 |
| `tray.py` | 托盘 | 青绿渐变 + 白对勾 + 红点角标、右键菜单、悬停提示 |
| `autostart.py` | 系统 | 开机自启（v1.10.53 起以管理员计划任务为主）：`task_xml()` / `_create_task()` / `_delete_task()` / `_task_exists()` / `_task_text()`（`schtasks /Create /XML /F`，任务名 `DailyChecker`，登录触发 + InteractiveToken + HighestAvailable，静默以管理员拉起）；旧 HKCU Run 键（值名固定 `DailyChecker`）保留读取 `current_value()` / `_get_run_value()`、删除与回退；`is_enabled()` 任务优先、兼容旧键；`enable()` 建任务成功后删旧 Run 值；`disable()` 两者都删；`repair()` 便携自愈 + 旧 Run 自启迁移 + 任务路径过时重建 |
| `DailyChecker.spec` / `assets/` | 构建 / 资源 | PyInstaller onedir（v1.7.34 起）：`EXE(exclude_binaries=True)` + `COLLECT(contents_directory="_internal")`，`console=False`、不启用 UPX；图标 png / ico 在 `_internal\assets\` |

## 4. 关键不变量（改代码前必须看）

| 不变量（一句话） | 代码位置 |
| --- | --- |
| 「未完成」唯一判定走 `effective_failed()`，首页统计/关注列表/托盘角标/侧栏数字统一走 `home_attention_visible()`；`forced` 完全退出首页体系，`done` 仍参与异常提醒 | `core.py` |
| 规则解析优先级固定 `rule_map[name]` 非空且有效 → `default_rule` → 旧版 `methods` 推断 → `DEFAULT_RULE_MAP`；`is_game_bound()` 只认有效显式绑定 | `core.py rule_id_for()` / `is_game_bound()` |
| `rule_ext()` 在规则 `ext` 与游戏 `extension` 双空时回退 `".log"`，防止整读程序根目录 | `core.py rule_ext()` |
| 高级规则（`advanced=True` 且 `scan_folder` 非空）直接返回 `rule_scan_folders()` 的目录，不加程序根目录、不套 `check.log_folders` | `core.py rule_is_advanced()` / `rule_scan_folders()` / `Engine._candidate_folders()` |
| 本轮「今天」基准由 `Engine._check_date` 定格，`keyword_today` / `file_today` / `log_today` / 无错天数必须同源 `_today_key()` | `core.py Engine.run_check()` / `_today_key()` |
| MFAA 关键字命中必须经 `_keyword_hit_valid()` 过滤 0 秒假完成与控制器初始化失败段；终末地完成判定锚定 `DailyRewardStart` 成功事件（不是启动注册动作 `MXU_KILLPROC`） | `core.py _keyword_hit_valid()` / `BUILTIN_RULES` |
| 无错天数全集走 `Engine._streak_game_names()`；容器判定 `_has_hit_subdir()` 只认 `mfaa*` 开头或与映射键精确相等 | `core.py` |
| 异常归属 `_resolve_game_name()` 先做程序目录精确匹配（`normcase` 逐层比对），再套容器判定跳过，最后才走关键词映射「包含即命中、取最长」 | `core.py _resolve_game_name()` |
| `onerror` 过滤是总开关 AND 每行开关，唯一判定入口 `game_error_check_enabled()`，且过滤放在 `_resolve_game_name()` 之后 | `core.py game_error_check_enabled()` / `Engine.scan_errors()` |
| 程序不存在自动移除只在主线程 `_on_check_finished()` 执行，且必须过三道护栏：`missing_program_guard`、`_drive_alive`、`bulk_block`（`missing >= 5 且 >= 2/3`）；自动移除的程序不再进通知与 toast | `core.py`、`app.py` |
| 推送判定唯一入口 `plan_notify()`；`mark_notified()` 只在真的发出去后调用；状态文件 `notify_state.json` 独立存储，损坏备份 `.corrupt` 后回落「今天没推过」 | `core.py` |
| 单实例 IPC 键按配置目录哈希隔离；IPC 消息 `{show, hidden, cli, req_id, wait}`；`win._cli_waiters` 由 `_complete_cli_round()` 回执；忙时 CLI 检查入 `_cli_queue`、通知入 `_cli_notify_queue`；`--quit-after` 强制生效 | `app.py`（`ipc_key`、`dispatch_payload()`、`_complete_cli_round()`） |
| `config_dir()` 可写探测按「程序根目录 → `%APPDATA%\DailyChecker`」，结果缓存 `_CONFIG_DIR_CACHE`；探针按 pid 命名，测试须整体替换 `core.config_dir` | `core.py config_dir()` |
| 状态文件原子写 `.tmp` + `fsync` + `os.replace`；`save_config()` 持 `_CFG_LOCK` + pid 临时文件；新增 dict/list 型 `check` 字段必须进 `_CHECK_DICT_FIELDS` / `_CHECK_LIST_FIELDS` | `core.py` |
| 开机自启值名固定 `DailyChecker`（**不可**改成 `AutomateUpdater`）；默认配置不得内置任何真实钉钉凭证；v1.10.53 起程序必须管理员运行：`spec` 的 `uac_admin=True` + `app._ensure_admin()` 源码自动提权（`--elevated-retry` 防循环）、exe 清单与自启计划任务都要求最高权限，新增结束进程 / 停服务 / 关设备能力不得假设非管理员可执行 | `autostart.py`、`app.py`、`DailyChecker.spec`、`core.py DEFAULT_DING` |
| 程序库条目按**名称唯一**（`upsert_program` 覆盖同名，`get_programs` 同名留最后一个、丢缺名/缺路径脏条目）；主 exe 探测 `probe_main_exe()` 是猜测不是事实；`importable_games()` 过滤 `removed_games` / `check.excluded`；参数必须经 `split_args()` 去成对引号再交给 `subprocess`；`.lnk` 快捷方式（v1.10.43）必须先经 `shortcut.resolve_shortcut()` 解析成真实目标再启动（直接 `Popen` 会报 WinError 193），解析失败抛中文 `ValueError` | `automation.py`、`shortcut.py` |
| 程序库日常状态必须与游戏列表同源（`ProgramsPage._game_map()` + `ProgramRow.set_records(..., game=...)` 复用 `GameRow` 判定），禁止另写一份判定；检查与逐项检查完成后调用 `refresh_program_records()` | `app.py`、`programs_page.py`、`automation_page.py` |
| 队列刷新时间优先级固定：单程序覆盖 → `core.DAILY_REFRESH_TIMES`（49 键含别名）→ `settings.default_refresh_time` → `DEFAULT_SETTINGS`；`automation.infer_refresh_times()` 以官方默认表为基准，历史等待步骤只补充表外程序 | `queue_engine.py item_refresh_time()`、`core.py game_daily_refresh_time()`、`automation.py infer_refresh_times()` |
| 队列执行：可执行判定集中在 `queue_engine`（先 `check_queue_cycles()` + `build_execution_plan(cycle_meta=...)`；`judge_executable()` 仅作对应不到日志项目时的兜底）；任务→检查项目匹配 `core.match_game_name()` / `match_game_by_path()`；自动重跑每任务每周期最多 1 次（`auto_rerun_cycle` 周期键）；手动执行（`manual=True`）未完成项全部重跑、已完成仍跳过；标签按 kind 类型识别、AND 语义；同一时刻只允许一个 `queue_worker`；停止时运行中强杀记失败、未执行不写持久字段；`QueueRunner._save()` 每次落盘同步最新 `last_run.entries` | `queue_engine.py`、`core.py`、`queue_window.py`、`app.py` |
| 队列 CLI：`--run-queue` / `--check` 按参数顺序执行（`parse_cli()` 保序解析）；无常驻实例时退出码 0=全部成功 / 1=有失败或停止 / 2=参数错误；转发 `--run-queue --quit-after` 只关执行窗口不退出常驻实例 | `app.py` |
| UI 重建/着色硬约束：`scoped()` 为无 objectName 控件分配唯一名（禁止共用 `#scoped`）；`QPainter` 用 `qc()` 不用 `QColor(rgba(...))`；图标按钮自身样式表必须同时写 `font-family:"<icon_font_family()>"` 与 `padding:0px;min-height:0px;`；列表重建清空旧控件先 `hide()` 再 `deleteLater()`；工具栏按钮文案简短防截断 | `theme.py scoped()` / `qc()`、`queue_page.py`、`queue_window.py` |
| 运行日志与队列日志保留上限均为 7 天（`automation.LOG_KEEP_DAYS` / `queue_engine.LOG_KEEP_DAYS` / `core.cleanup_runtime()`），与五个项目日志策略一致 | `automation.py`、`queue_engine.py`、`core.py` |
| v1.10.38 起不得再引入脚本链模块或 `automation.chains` 逻辑；`_ChainLogger` 仅为历史类名，实际服务队列/程序库运行日志 | `automation.py`、`app.py` |

## 5. 常见坑（现象 → 原因 → 怎么避免）

| 现象 | 原因 | 怎么避免 |
| --- | --- | --- |
| 跨午夜检查后误判未完成 / 无错天数记错日 | 判定与统计用 `time.localtime()` 最新时刻，跨零点后日志变成「昨天」 | 全链路用 `Engine._check_date` / `_today_key()` |
| 15/20 款游戏无错天数冻结 | 全集只用 `_maawork_dirs()` 顶层命中项，容器判定把 `MaaAgentBinary` 当分组目录 | 走 `_streak_game_names()` + 收紧 `_has_hit_subdir()` |
| 异常连坐挂到「明日方舟」并清零无错天数 | `_resolve_game_name` 只走关键词映射，`My-maawork` 含 "maa" | 程序目录精确优先于关键词映射 |
| 规则/游戏后缀双空时扫描极慢 | `rule_ext` 返回 `None`（不过滤），整读程序根目录 | 双空回退 `".log"`；要扫其它后缀显式填 `ext` |
| 「检查显示未完成但我做完了」 | 日志不在 `logs/log/debug` 顶层、文件时间不对、关键字与脚本输出不一致，或触发 MFAA 0 秒假完成过滤 | 高级规则补 `scan_folder`；核对 `_keyword_hit_valid()` 过滤条件；`_contains_gbk()` 全文件 256KB 分块 + 4 字节重叠扫描 |
| PC 前台项 0 秒假完成 / `Win32 控制器未选择窗口` | 把 MFAA 实例 `BeforeTask` 改成 `None` 并以为 `--autostart` 会拉起游戏窗口；`--autostart` 只负责自动开始任务队列 | PC 前台 Win32 项目必须保留 `BeforeTask=StartupSoftwareAndScript`，参数用 `-i "日常任务"` 等实例参数 |
| 终末地误判已完成但 MaaEnd 实际失败 | `MXU_KILLPROC` 只是 MXU 启动时注册自定义动作名，每次启动都会打印 | 完成判定锚定 `Tasker.Task.Succeeded] [details={"entry":"DailyRewardStart"`；注意该关键词仅代表「日常奖励」子任务成功 |
| 01:00 计划任务自动化 3 秒退出、没跑 | 固定单实例 IPC 键被源码调试实例抢占，参数被转发给空配置实例 | `app.py` IPC 键按 `config_dir` 哈希隔离（v1.10.36） |
| 程序目录不可写后设置丢失 | 写盘抛 OSError 被 Qt 槽吞 | `config_dir()` 探测回落 `%APPDATA%\DailyChecker` |
| 盘临时掉线导致整份清单被清空 | 自动移除无护栏 | 三道护栏 + `bulk_block`（≥5 且 ≥2/3 整轮不删） |
| 手动标记在总览生效、列表页不生效 | 列表行直接看 `it.daily` | 徽章与边框只走 `effective_failed()`（`Game.eff_failed` 由 `MainWindow._annotate` 写） |
| 检查结束后行上的 `streak` / `suspicious` 还是旧值 | 这些字段在全部 `item_ready` 之后才回写 | 等 `_on_check_finished()` 统一重刷行 |
| 命令行 `--check` 单发等满 3600 秒 | `_cli_waiters` 非空但没调 `_complete_cli_round()` | 一轮结束即调，与 `--quit-after` 解耦 |
| 主题切换后部分文字残留旧配色 | 内联着色控件未记 `_fg_key` | `refresh_theme()` 调 `pages.retint_subtree()` |
| 关窗后托盘图标不可用导致窗口找不到 | `self.tray is not None` 不代表图标显示成功 | `closeEvent` 判 `tray.isVisible()`，不可用时 `showMinimized()` |
| 只复制了 `DailyChecker.exe`，双击报缺少 DLL / 起不来 | onedir 依赖同级 `_internal\`（PySide6 与 `assets\` 都在其中） | 部署/迁移时 `DailyChecker.exe` 与 `_internal\` 一起复制 |
| 步骤卡 / 队列卡的图标按钮看不见、没反应区 | 全局 QSS `QWidget{font-family}` 覆盖 `setFont` 的图标字体，`QPushButton{padding:4px 14px}` 又把 26px 按钮内容区压成负 | 按钮自身样式表写 `font-family:"<icon_font_family()>";padding:0px;min-height:0px;` |
| 带空格/引号的启动参数传给子进程后多出一对引号 | `shlex.split(posix=False)` 保留引号，`list2cmdline` 再转义成内嵌引号 | 参数统一走 `split_args()` 去成对引号（automation / queue_engine 各一份） |
| 浅色主题下选中行纯黑 | `QPainter` 用 `QColor(rgba(...))`，字符串 QSS 颜色不是合法 QColor → 黑 | 用 `theme.qc()` |
| 执行窗口中间残留半个字 / 旧提示 | `_clear()` 只 `deleteLater()`，旧占位标签在事件循环处理完前仍可见 | 重建清空一律先 `hide()` 再 `deleteLater()` |
| 离屏测试断言子控件显隐全挂 | 父窗口未 `show()` 时子控件 `isVisible()` 恒 False | 断言显隐用 `isHidden()`；完整内容断言用 `ElideLabel.full_text()` |
| 浅色主题下近白卡片与页面背景融成一色 | 浅色壁纸提亮页底与 `palette.card` 撞色 | `theme.card_color()` 浅色分支叠 4% 文字色暗化 |
| 深色主题下日志框 / 文本框变成刺眼纯白 | 构造时漏调 `_restyle_log_box()` | 构造时即调，`_restyle_auto_ui()` 统一重刷 |
| 回看上次执行显示「运行中」且计时一直涨 | 上次崩溃/断电残留的 running/pending 被原样展示 | `QueueExecWindow.load_last_run()` 归一为 failed「上次运行中断」 |
| v1.10.38 后旧测试报 `No module named 'chain_relay'` / `No attribute 'ScriptStep'` | 脚本链模块已彻底移除，历史测试针对已删除功能 | 不再运行针对脚本链的旧测试；以当前有效回归脚本为准 |

## 6. 配置与状态文件

数据根目录 `data_root(cfg)` 默认 = `config_dir()`（程序根目录可写就用同目录，否则 `%APPDATA%\DailyChecker`），可被 `check.cache_dir` 覆盖；`config_path()` = `<config_dir>/config/config.json`。

| 文件 | 写方 / 读方 | 损坏或回落行为 |
| --- | --- | --- |
| `config/config.json` | `save_config()`（主线程为主）写；`load_config()` 读并做 `_sanitize_check_cfg()` + 多代迁移 | 损坏先备份 `.corrupt` 再回落默认值；`_CHECK_DICT_FIELDS` / `_CHECK_LIST_FIELDS` 清洗坏嵌套类型；一次性升级迁移 |
| `error_detect_state.json` | `Engine.save_error_state()` / `load_error_state()` | 顶层损坏留 `.corrupt` 回默认；`games` 逐项 `int()` 夹 ≥0，`game_last_dates` 只留非空字符串；连续无错天数长期累积，绝不进 `cleanup_runtime()` 删除名单 |
| `notify_state.json`（`{last_date, last_time, last_source, last_count}`） | `mark_notified()` / `load_notify_state()` | 文件存在但 JSON 坏或顶层非对象 → 备份 `.corrupt` 后按「今天没推过」；原子写 + `_NOTIFY_LOCK` + pid 临时文件 |
| `DailyCheck.txt` | `Engine.save_daily_log()` | 最近一次日报，可重建 |
| `config/check_history.json` | `history.record()` / `history.load()` / `history.export_to()` | 最近 60 次检查历史，供总览与程序库卡片展示；v1.10.44 起可由检查历史页「导出记录」导出 CSV / 文本；坏文件回退空结构 |
| `crash.log` | `_excepthook()` | 60 秒同类合并 + 1MB 轮转 + 600 行截断；`cleanup_runtime()` 清超 7 天旧轮转与 `*.tmp` |
| `config/automation_logs/auto-YYYY-MM-DD.log` | `automation._ChainLogger.write()` 追加写；`cleanup()` 清 7 天前旧文件 | 写失败静默忽略（不影响运行）；损坏无特殊处理，仅文本日志 |
| `config/queue_logs/queue-YYYY-MM-DD.log` | `queue_engine._QueueLogger.write()` 追加写；`cleanup()` 清 7 天前旧文件 | 写失败静默忽略（不影响运行）；仅文本日志 |
| `config/queue_state.json` | `queue_engine.save_queue_state()`（pid 临时文件 + fsync + `os.replace` + 模块锁）写；`load_queue_state()` 读 | 文件坏 / 非对象 → 备份 `.corrupt` 后回默认 `{}`；字段：`version` / `items{item_id:{last_success,last_failure,fail_count,last_status,auto_rerun_cycle,extra_retry_date,durations,last_output_tail}}` / `emu_dirty`（v1.10.53 关闭失败待清理的 MuMu 多开号列表）/ `last_run{run_id,trigger,started_at,ended_at,status,entries[]}` / `updated_at`；`_save()` 每次落盘都写入 `last_run.entries`；队列项删除时级联清状态 |

## 7. 怎么扩展

| 扩展点 | 固定接点 |
| --- | --- |
| 新增判定方式 | `core.py:METHODS` / `METHOD_KEYS` / `METHOD_SHORT` + `Engine._match_method()`；3 种方式任一命中即完成 |
| 新增内置游戏 / 规则 / 文件夹映射 / 默认刷新时间 | `core.py:DAILY_GAMES` / `BUILTIN_RULES` / `DEFAULT_RULE_MAP` / `DEFAULT_FOLDER_MAP` / `DAILY_REFRESH_TIMES`；规则引号保持 ASCII 直引号；刷新时间国服 UTC+8，多时点按最晚主日常节点 |
| 新增 `check` 配置键 | `load_config()` 默认值 + `_sanitize_check_cfg()` 对应 `_CHECK_DICT_FIELDS` / `_CHECK_LIST_FIELDS`（若为 dict/list）+ 迁移函数（若替代旧键） |
| 新增通知模板 / 渠道 | 日常模板：`NOTIFY_TEMPLATE_KEYS` / `DEFAULT_NOTIFY_TEMPLATES` + `Engine._render_notify()` + `plan_notify()` / `NotifyWorker`；队列与已完成类模板：`automation.py`（`DEFAULT_DONE_NOTIFY_TEMPLATE` / `DEFAULT_DAILY_DONE_NOTIFY_TEMPLATE` + `render_queue_done_notify_text()` / `render_program_daily_notify_text()`）；统一读写与预览：`notify_templates.py`（`SPECS` / `all_templates()` / `save_all()` / `preview()`） |
| 新增页面或页面控件 | 对应视图类 + `app.py` 导航映射（`AUTO_SUB_KEYS` / `TITLES` / `PAGE_INDEX` / 快捷键）；内联着色控件记 `_fg_key` 并在 `refresh_theme()` 调 `pages.retint_subtree()` |
| 新增按游戏索引的配置表 | 改名必须走 `core.rename_game()` 全表迁移（涉及 `rule_map` / `methods` / `thresholds` / `threshold_enabled` / `error_check_map` / `folder_map` / `fixed_marks` / `manual_states` / `excluded` / `manual_order` 等） |
| 程序库新增字段 / 参数探测规则 | `automation.py`：`get_programs()` / `upsert_program()` / `_ProgramDialog` / `detect_args_for()`；新配置键一律挂在 `automation` 段（`automation_cfg()` 里 `setdefault`） |
| 图标按钮 / 自绘控件配色 | 图标 QPushButton 用 `_mini_btn` 模式（自身样式表含 `font-family:"<icon_font_family()>"` + `padding:0px;min-height:0px`）；`QPainter` 配色只用 `theme.qc()`；容器级着色用 `scoped()`；标签配色用 `Palette.tag_bg` / `p.accent` / `p.success` / `p.danger` |
| 队列新增标签规则 / 判定调整 | `queue_engine.py`：标签操作统一走 `add_tag()/rename_tag()/change_tag_kind()/delete_tag()`（内置标签锁死；改类型冲突检测在此）；前后台归类只改 `item_sched_kind()`（按 kind 类型，无标签默认前台）；混类型清洗在 `sanitize_queue()` |
| 队列新增调度规则（并发 / 门控 / 重跑） | `queue_engine.py QueueRunner._fill()`（槽位配对与 `gate_until` 门控）+ `_on_failure()`（重跑上限与队尾重排）+ `_stop()`（停止语义）；并发钳制在 `concurrency`（1..2），新配置键一律挂在 `queue` 段的 `settings`（`DEFAULT_SETTINGS` + `sanitize_queue()`） |
| 队列页面新交互 | `queue_page.py`（页面自持 `reload()` 重建卡片）；运行控制统一经 `MainWindow.start_queue()/stop_queue()`，CLI 顺序走 `_begin_cli_sequence()/_advance_cli_sequence()`；手动执行临时上限经 `ManualRunDialog` → `app._queue_manual_retry` → `_queue_settings()`，不改全局配置 |

## 8. 怎么验证

```powershell
pip install PySide6 pillow pyinstaller
python app.py                       # 直接运行
python app.py --check               # 命令行跑一轮，不自动发通知
python -m PyInstaller DailyChecker.spec --noconfirm --clean
```

- v1.7.34 起为 onedir：产物 `dist\DailyChecker\`（`DailyChecker.exe` + `_internal\`）；部署时 `DailyChecker.exe` 与 `_internal\` 必须同级整体复制，`config_dir()` / `data_root()` 取 exe 所在目录（不是 `_internal\`）。
- 常驻一键冒烟：仓库根 `verify_smoke.py`（ruff F/B/E9 + 文档一致性 + 报告 / 队列时间 / 诊断包纯逻辑，约 1 秒）与 `check_docs.py`（版本号 ↔ README / update.md / PROJECT.md）；详细回归仍放 `_test/`（不入库），命名 `verify_dc_v<版本>.py`；核心逻辑改动补纯 Python 断言，UI 改动补离屏完整构建 `MainWindow` 冒烟（`win._save_cfg` 打 no-op，否则写真实配置）。
- 测试隔离：`core.config_dir = lambda: TMP` 整体替换函数（改缓存变量无效）；截图/审计把 `core.data_root` 指到临时目录，避免误写「今天已推送」；截图前改 `core.APP_ID` 防撞单实例。
- 当前有效回归（Python 3.15 + PySide6 6.12）：`verify_dc_v190_queue.py`、`verify_dc_v190_scheduler.py`、`verify_dc_v19111.py`（按钮文案已按 v1.10.38 的「预览」「导入」更新）、`verify_dc_v19112.py`、`verify_dc_v19114.py`–`verify_dc_v19118.py`、`verify_dc_v19120.py`、`verify_dc_v19127.py`–`verify_dc_v19129.py`、`verify_dc_v19132.py`–`verify_dc_v19134.py`、`verify_dc_v19136.py`、`verify_dc_v19138.py`、`verify_dc_v19139.py`、`verify_dc_v19140.py`；其中 `verify_dc_v19132.py` 覆盖 21 项刷新时间清单与 `08:00` 剑与远征启程、`verify_dc_v19138.py` 覆盖脚本链移除、三态色条、手动重跑上限、程序库状态同源、7 天日志与 IPC 隔离、`verify_dc_v19139.py` 覆盖设置页集中配置自动化通知渠道与钉钉凭据、统一/分别切换与 `--check` 归属、`verify_dc_v19140.py` 覆盖刷新时间检查窗口、跨天日志行时间戳过滤与会话结束汇总通知、`verify_dc_v19150.py`–`verify_dc_v19153.py` 覆盖通知模板与折叠卡片、返回码判失败与 WeGame 通知、日志页双来源与旧日志范围、v1.10.53 队列智能看护 + 必须管理员运行 + 自启改管理员计划任务（179 项）、`verify_dc_v19154.py` 覆盖 v1.10.54 执行守护与错误处理（39 项）、`verify_dc_v19155.py` 覆盖 v1.10.55 熔断通知/启动异常提示/托盘日志入口、`verify_dc_v19156.py` 覆盖 v1.10.56 弹窗拦截/TOPMOST 置顶/程序库优先级/双通道静默与连续重复行判失败（50 项）、`verify_dc_v19157.py` 覆盖 v1.10.57 SSL 关键词移除/重复行双门槛与高频轮询高门槛/弹窗防误关（33 项）、`verify_dc_v1958.py` 覆盖 v1.10.58 旧日志清理增强（onerror*/cap* 文件夹递归）/每日自动清理/队列窗口槽位卡（19 项）；`ui_snapshot_v1958.py` 离屏构建 MainWindow 逐页截图验收。
- 历史失效回归：针对已移除脚本链、旧导航索引或旧按钮文案的 `_test/verify_dc_v190_queue_page.py`、`verify_dc_v190_queue_cli.py`、`verify_dc_v190_queue_window.py`、`verify_dc_v191.py`–`verify_dc_v19110.py`、`verify_dc_v19119.py`、`verify_dc_v19130.py`、`verify_dc_v19135.py` 不再作为通过基准；其中 v1.9.0 三个窗口/CLI 脚本在本机 Python 3.15 下另有既有段错误/断言问题（与基线一致）。
- 提交前确认：`config/config.json`、真实钉钉凭证、状态文件未入库；版本号与 `core.APP_VERSION` 一致；`crash.log` 无新增异常；`git status` 中无测试脚本或截图残留。

## 9. 已知边界与未验证项

**已知边界**：
- 只读自动化程序日志，不读游戏客户端日志；高级规则的 `scan_folder` 支持相对路径（相对 `Game.program_dir`）、绝对路径、`%ENV%`、`;` 分隔多条。
- 默认配置不含任何真实钉钉 Webhook / 密钥；`update.md` v1.7.33 记录本机 `config/config.json` 曾含真实凭证，列为安全待办（建议轮换）。
- 托盘图标不可用时（Server Core / 资源管理器异常）关窗退化为最小化到任务栏。
- **onedir 分发（v1.7.34）**：`DailyChecker.exe` 必须与同级 `_internal\` 一起部署/移动，单独拷走 exe 不能运行；已在本机完成构建、隔离 `--check` 冒烟与部署重启，未做代码签名与多版本 Windows 矩阵实测。
- **MFAA 假完成过滤**：`_keyword_hit_valid()` 过滤「命中行及后 2 行含 0 秒用时」或「同执行段控制器初始化失败」。若某脚本真实在 0 秒内完成并输出相同关键字，会被误过滤；当前业务场景不存在此类脚本。
- **日常检查窗口按刷新时间（v1.10.40）**：`app.check_since_overrides(cfg)` 由队列任务 `refresh_time` 经 `queue_engine.latest_refresh_point()` 算出 `{游戏名: epoch}`，由 `MainWindow._apply_check_windows()` 写入 `Engine.since_overrides`（`start_check` / 规则变更 / 重扫 / 重载时刷新）；刷新时间 `00:00`、未配置或映射不到检查项目的任务沿用自然日 00:00。`_keyword_hit_valid(..., window_start)` 对带 `[YYYY-MM-DD HH:MM:SS]` 行首时间戳的日志只认 `>= window_start` 的命中行与控制器失败标记，无时间戳日志维持整文件语义。队列 `Engine.scan_cycle()` 与界面 `Engine.scan_item()` 必须保持同一刷新周期口径。
- **队列结束汇总通知（v1.10.40）**：`_maybe_queue_final_notify()` 以 `already_today=False` 调 `core.plan_notify()`，使 `daily_first` 档位在会话结束时仍放行一次最终汇总；`off` 档位、`final_check_notify=False`、用户停止、结束前检查失败/取消、无通知渠道仍拦截；「已有通知 worker 在途」时跳过且不标记已发。
- **终末地完成判定**：`DailyRewardStart` 成功事件仅锚定「日常奖励」子任务成功，不代表整条 MaaEnd 链全部成功；若需要整链成功判定需在 `core.BUILTIN_RULES` 与部署规则同步调整。
- **`build_execution_plan()` 手动执行口径**：手动执行仍受周期完成限制（已完成仍跳过），与「手动全部重跑」的直觉存在偏差；当前按既有语义保留，如需改动需同步回归与文档。
- **通知配置集中化（v1.10.39）**：「设置 → 通知」页内同时管理日常检查与自动化的渠道、钉钉机器人凭据与连通性测试；分别设置时未填独立 Webhook 且 `dingtalk_source=daily` 回退日常凭据。`--check` 属日常检查（走 `core.get_notify_channels()`），`--run-queue` 属自动化（走 `automation.notify_channels()`）。
- **队列执行（v1.9.0 起）**：调度器 / 页面 / 执行窗口 / CLI 通过离屏断言与端到端假进程测试，含真实子进程冒烟；真实大型自动化程序的前后台配对时序未逐个实测；任务 stdout/stderr 不落盘（v1.10.44 起失败任务会把输出末尾 20 行读进日志与详情，临时文件即用即删）；`.lnk` 快捷方式（v1.10.43）由 `shortcut.resolve_shortcut()` 解析真实目标后启动（仅覆盖目标可执行文件，目标为 UWP/协议链接等非文件目标不支持）。
- **程序库主 exe 探测**：依赖目录布局（同名 exe / "maa" 关键字 / 最大体积三层猜测），对多层嵌套目录（主 exe 在子目录）只扫顶层；「从游戏列表导入」未探测到主 exe 的不列出。
- **wait 等待步骤历史数据（已移除功能）**：v1.10.38 移除脚本链，历史配置中的 `automation.chains` 仅由 `automation.infer_game_process_names()` / `infer_refresh_times()` / `migrate_finish_v11019()` 作兼容读取，不再作为功能配置；部署配置已清除该字段，21 项 `refresh_time` 与 21 项 `game_process` 均显式给出，不会回退到历史链。

**未验证 / 待验证（不要写成通过）**：
- UI 全量走查（不同字体缩放 / 深浅主题 / 窄窗口下的布局与交互）：已按示例图核验三页与执行弹窗，其余组合低优先级补测。
- 长文本详情 / 大清单滚动 / 规则库边界输入：低优先级补测，未跑。
- 本次文档核对未重新执行真实钉钉推送与 24h 后台定时长稳。

---

# 附录：原《PROJECT.md》全文与逐版本补记（原文保留）

> 以下章节编号属于原始文档，与正文 §1–§9 无关。附录截止 v1.7.30，v1.7.31–v1.7.33
> 的当前行为（便携自愈、无错天数/异常归属/CLI 忙时/双空后缀/大面积缺失阈值 2/3、
> `notify_state.json` 损坏 `.corrupt`、跨午夜检查基准）请以正文 §4/§6 与 `update.md` 为准。

---

# PROJECT · 项目地图（给 AI / 开发者）

> 本文面向「需要接着改这份代码」的人或 AI。读完应该能回答：代码在哪、数据怎么流、哪些约定不能破、改完怎么验证。
> 人类用户请看 [README.md](README.md)，版本变更请看 [update.md](update.md)。

**30 秒版**：`core.py` 是不带 Qt 的纯逻辑引擎（规则 / 扫描 / 状态 / 通知），`app.py` 是窗口 + 后台线程 + 单实例入口，`pages.py` 是各个页面，`widgets.py` / `theme.py` 是共用控件与主题。所有业务判定集中在 `core.py`，**改判定逻辑优先改 core，不要在 UI 里复制一份**。

---

## 1. 定位与边界

| 做什么 | 不做什么 |
| --- | --- |
| 扫描本机**自动化程序**写出的日志，判定每款游戏的「今日日常」是否完成 | 不读取游戏客户端日志，不联网查游戏账号数据 |
| 监控 `on_error` / `screencap` 异常目录、`debug` 日志体积、连续无错天数 | 不自动执行游戏 / 脚本，不修复异常 |
| 提供 GUI、托盘、定时检查、钉钉通知、命令行一次性检查 | 不更新任何程序（那是姊妹项目 [automate-updater](https://github.com/DADiDiDiDA/automate-updater) 的职责） |

同套 UI 框架的两个仓库（`daily-checker` / `automate-updater`）里 `app.py` 前 ~110 行、`theme.py`、`backdrop.py`、`widgets.py` 大量代码是同源的；在一个项目修了通用控件的坑，记得评估是否要同步到另一个。

## 2. 运行环境

- Windows 10/11（用了 `explorer`、`ctypes` 亚克力、注册表自启、系统托盘）
- Python 3 + `PySide6`；`pillow` 用于图标；`pyinstaller` 打包单文件 exe
- `core.py` **只依赖标准库**（`urllib` / `json` / `threading` / `dataclasses`…），不 import PySide6，可单独在纯 Python 环境里测试
- 子进程需静默：Windows 下用 `CREATE_NO_WINDOW`

## 3. 文件地图

| 文件 | 层 | 职责 / 关键入口 |
| --- | --- | --- |
| `core.py` | 逻辑 | 常量与内置数据（20 款游戏 / 6 条规则 / 20 条映射）、配置读写与迁移、规则库 CRUD、扫描与判定 `Engine`、消息构建与钉钉发送 |
| `app.py` | 应用 | `CheckWorker` / `NotifyWorker` / `TestDingWorker` 后台线程；`MainWindow` 窗口、导航、托盘、单实例 IPC、命令行解析、`main()`、`_excepthook` |
| `pages.py` | 页面 | `DashboardView`（总览）、`GameListView` / `GamesPage`、`RulesView` / `GameRulesView` / `FolderMapView`（判定规则三子页）、`SettingsPage`，以及全部 `ThemedDialog` 弹窗 |
| `widgets.py` | 控件 | `NavButton` / `Card` / `Badge` / `Chip` / `GameRow` / `StatTile` / `Toast` / `ToggleSwitch` / `ThemedCombo` / `NumberStepper` / `WrapLabel` / `SuffixMultiSelect` 等 |
| `theme.py` | 主题 | 3 套皮肤 × 明暗共 6 套调色板；`THEME` 单例；`tint()` / `flat()` / `scoped()` 内联样式工具 |
| `backdrop.py` | 背景 | 玻璃模糊背景绘制 / 实时取景 |
| `tray.py` | 托盘 | 图标绘制（青绿渐变 + 白对勾 + 红点角标）、右键菜单、悬停提示 |
| `autostart.py` | 系统 | 开机自启注册表读写，值名 `DailyChecker`（**不要**改成 `AutomateUpdater`，会与姊妹项目互相覆盖）；`repair()` 便携自愈（启动时把 Run 键里指向旧位置的路径改写为当前路径） |
| `DailyChecker.spec` | 构建 | PyInstaller onefile 配置，`assets/` 打进包，`console=False` |
| `assets/` | 资源 | 图标 png / ico |

依赖方向（**单向，不要反向 import**）：

```
app.py  ──>  pages.py  ──>  widgets.py ──> theme.py
   │             │                └──> backdrop.py
   └──> core.py（纯逻辑，不认识任何 Qt 类）  <── pages.py 也直接调用
```

`app.py` 通过 `Signal` 把 worker 结果送回主线程；`pages.py` 通过行级 signal 把用户操作冒泡给 `MainWindow`（例如 `game_edit_requested`），页面之间不互相持有引用。

## 4. 核心数据模型

**`GameConfig`（`core.py`，静态定义）**：`name / folder / target / extension / success_message`。`folder` 一律是「自动化程序根目录」，不是日志子目录；旧配置填到 `logs` 层时由 `program_dir_of()` 自动上退一层。

**`Game`（`core.py`，运行时对象，dataclass）**：

| 字段 | 含义 |
| --- | --- |
| `key / name / folder / target / extension / success_message` | 定义部分 |
| `program_dir` | 实际用于扫描的目录 |
| `daily` | `done` / `failed` / `unknown` |
| `detail / files_scanned / rule` | 失败原因、扫描文件数、规则说明（tooltip） |
| `log_size / threshold_mb / suspicious` | `debug` 顶层 `.log` 体积、阈值、是否存疑 |
| `error_flags` | `on_error` / `screencap` 集合，`has_error` 是其布尔视图 |
| `streak / state / scanned / excluded` | 连续无错天数 / `idle·running·done` / 本轮是否已检查 / 用户排除 |

**规则 dict**：`{id, name, methods[], keyword, file_target, ext, note, advanced, scan_folder}`。`methods` 取值见 `METHODS`（`keyword` / `keyword_today` / `log_today` / `file_exists` / `file_today`），任一命中即完成；`ext` 为空 = 不过滤后缀。

**高级规则（v1.7.15）**：`advanced=True` 且 `scan_folder` 非空时，这条规则自己决定去哪儿找日志 —— `Engine._candidate_folders()` 直接返回 `rule_scan_folders()` 解析出的目录，**不再**加程序根目录、也不套 `check.log_folders`。`scan_folder` 支持相对路径（相对 `Game.program_dir`，推荐，换盘不用改规则）、绝对路径、`%ENV%`、`;` 分隔多条。判定入口统一是 `rule_is_advanced()`（开了但没填目录 = 没开），改判定别在 UI 里另写一套。

**`manual_states`**：`{游戏名: {"state": "done|failed|forced", "date": "YYYY-MM-DD"}}`；`fixed_marks` 是「已修复」的独立日期标记。**两者都只当天有效**。

## 5. 配置结构（`config/config.json`）

顶层四段，加载由 `load_config()` 完成「内置默认值 → 浅合并用户文件 → `_migrate_merge_m9a()` 迁移」：

| 段 | 关键键 | 说明 |
| --- | --- | --- |
| `ui` | `preset`(acrylic/monet/miuix) · `theme`(auto/light/dark) · `blur` · `geometry` · `settings_tab` | 外观与窗口位置 |
| `background` | `close_to_tray` · `check_enabled` · `interval_min` · `auto_notify` | 后台行为 |
| `dingtalk` | `enabled` · `webhook` · `secret` · `channel` | **默认全空**，凭证绝不入库 |
| `check` | 见下 | 全部检查业务配置 |

`check` 段重点键：`threshold_mb`(默认 10) · `thresholds`(单游戏覆盖) · `log_threshold_check`(总开关) · `threshold_enabled`(分项开关) · `cache_dir`(数据目录覆盖，空 = 程序根目录) · `excluded` · `rules`(`None` = 用内置规则库) · `rule_map`(游戏→规则 id) · `default_rule` · `custom_games` · `methods` · `log_folders` · `folder_map` / `folder_map_removed` · `fixed_marks` · `manual_states` · `summary_sort` · `sort_mode` / `sort_special` / `manual_order` · `rules_sort` / `rules_unbound_first` · `scan_dirs` / `scan_excludes` / `scan_depth`。

**路径约定**（容易踩）：
- `config_dir()` → **先探测可写性**：程序根目录可写就用它（便携），否则回落 `%APPDATA%\DailyChecker`；结果缓存在 `_CONFIG_DIR_CACHE`（v1.7.20）。**测试/截图脚本用 `core.config_dir = lambda: TMP` 整体覆盖，不走缓存**。
- `default_cache_root()` = `config_dir()`（跟随回落）；`cache_dir()` → `config_dir()/config`（**名字叫 cache，实际放 `config.json`**）。
- `config_path()` = `config/config.json`；`error_detect_state.json` 与 `DailyCheck.txt` 在**数据根目录**（由 `Engine._cache_root()` 决定，可被 `check.cache_dir` 覆盖）。
- 旧版默认数据目录 `D:\Automate\Cache` 由 `migrate_cache_state()` 一次性迁移，条件是「未手动设目录 + 新位置无文件 + 旧位置有文件」。
- 状态文件原子写：先写 `.tmp` + `fsync` 再 `os.replace`；配置损坏时先备份 `.corrupt`。

## 6. 主流程

**一轮检查**（`MainWindow` → `CheckWorker` → `core.Engine.run_check`）：

1. `expire_marks(cfg)` 清掉昨天的记号 → `collect()` 组装 20 款 + 自定义游戏为 `Game` 列表。
2. 每个游戏：`rule_id_for(cfg, name)` 取规则 → `_candidate_folders()` 定位日志目录（高级规则 = 规则自带的 `scan_folder`；否则 `logs/log/debug/.log` 顶层）→ `_files_of()` 按后缀过滤 → `_match_method()` 按规则里的方式判定 → 写 `daily / detail / files_scanned`。
3. `scan_errors()` 遍历 `scan_dirs`（深度限制 + `excludes` 只写文件夹名）找 `on_error` / `screencap`，用 `resolve_folder_name()` 做「包含即命中、取最长」映射回游戏名。
4. `update_streaks()` 按自然日更新连续无错天数；`save_error_state()` / `save_daily_log()` 落盘。
5. `build_all_messages()` 生成四条通知文本，按设置分发；结果通过 signal 回主线程，`DashboardView.refresh_stats()` 与 `GameListView` 重绘。
6. 排序走 `sort_items(items, mode, manual_order, cfg)`（`cfg` 必须传，否则手动状态不生效）。

**单款重扫**：UI 改了某款游戏的规则 / 阈值 / 目录时，只重扫这一款并刷新对应行，不要整轮重来。

**规则解析优先级**（`rule_id_for`，**别改顺序**）：
`rule_map[name]` 非空且规则存在 → `default_rule` → 旧版 `methods` 推断 → 内置 `DEFAULT_RULE_MAP`。
`is_game_bound()` 只认「有效显式绑定」；`set_game_rule(name, "")` = 删除绑定（回到跟随默认规则）。

## 7. 判定语义（唯一口径，勿在 UI 里另写一份）

| 函数 | 语义 |
| --- | --- |
| `effective_failed(cfg, i)` | **唯一**的「未完成」判定：`failed` 手动状态 → 算未完成；`done` / `forced` → 永不算；否则看 `daily == "failed"`。排序、筛选、计数全部走它 |
| `home_attention_visible(cfg, i)` | 是否参与首页体系（统计卡片 / 标题 / 关注列表 / 托盘角标 / 侧栏数字）：`excluded` 或 `forced` 完全不参与；`done` 仍参与（异常照提醒） |
| `expire_marks(cfg)` | 启动时与每轮检查开始时调用，按日期清 `fixed_marks` + `manual_states`，返回是否有变化 |
| `rule_usage()` | 还有游戏在用的规则不允许删除 |

**默认规则只作用于「未设定」的游戏**；显式选「未设定」、绑定被删留下悬空 id，都跟随默认规则。程序检查规则页对未设定行显示「未设定（用默认规则：X）」且**不预选默认规则**（否则 `changed` 不触发，游戏永远留在置顶区）；手动选任何规则（含默认规则）都算已设定并取消置顶。

**无错天数统计（v1.7.32 修 H1）**：游戏全集一律走 `Engine._streak_game_names()`（= `all_games(cfg)` 剔除排除项、剔除已移除），**不要再用 `_maawork_dirs()` 的扫描结果当全集**。旧实现只统计到扫描根顶层命中项 + 容器误判，导致 15 款游戏日期冻结。容器判定 `_has_hit_subdir()` 只认「子目录名 mfaa* 开头或与映射键精确相等」，`MaaAgentBinary`/`maafw` 这类内部组件不算游戏目录。

**异常归属（v1.7.32 修 H2）**：`_resolve_game_name` 先做程序目录精确匹配（`program_dir`/`folder` normcase 逐层比对），再套容器判定跳过，最后才走关键词映射。不要改回「只走映射」——自定义游戏目录名无关键词时会把异常连坐挂到容器映射出的游戏（如 My-maawork → 明日方舟）并清零它的无错天数。

**CLI 忙时（v1.7.32 修 H12）**：`_cli_queue` / `_cli_notify_queue` 是唯一排队入口。转发 `--check` 撞上运行中检查必须入队等当前轮彻底结束再补跑，不能直接 return（旧实现消费旧轮 `_cli_override` → 吞自动推送 + 回执错轮）。`_complete_cli_round` 先补队列再回执；手动 F5 / 定时器不排队。

## 8. 关键不变量与已知坑

改代码前请默认这些约束成立；破坏它们会造成难以复现的 UI / 判定 bug。

**Qt / 控件**
- **Qt 槽里的异常会被吞**：`app.py` 装了 `_excepthook` 写 `crash.log`，并按「异常类型 + 位置」60 秒合并计数。UI 改动后务必看一眼 `crash.log`，界面「看起来正常」不代表没抛异常。
- **无父级 `show()` / `setVisible(True)` 会弹出顶层小窗**（历史上导致启动疯狂闪烁）。控件先加入布局再显示；重建列表用 `hide()` + `removeWidget()` + `deleteLater()`，**不要 `setParent(None)`**。
- **无选择器的 `setStyleSheet` 会级联进 `QTipLabel` / 子按钮**（历史上 tooltip 变黑底灰字）。内联样式一律走 `theme.scoped()` / `tint()` / `flat()`；容器透明写 `QScrollArea > QWidget {…}` 这类带选择器规则。
- 折行文字用 `widgets.WrapLabel`（同步 `heightForWidth` 的最小高度）；`setFixedHeight` 太小 + 垂直 padding 大会裁掉按钮文字。
- **页面顶部间距规范**：页面包裹层 `app.py` `wl.setContentsMargins(22, 14, 18, 18)`；规则库 / 程序检查规则卡片顶边距 8（`card.lay.setContentsMargins(16, 8, 16, 16)`）；设置页滚动外壳顶边距 8。不要压回 4px——那是「标题/按钮贴卡片白顶」的根源；程序检查规则页的完整机制说明在标题 tooltip 里，不要恢复成整段灰字。
- **列表行要卡片化**：规则库 / 程序检查规则的每一行都包在 `Card(padding=12)` 里（走 `card_color`，深色主题自动适配），不要裸排在渐变背景上，也不要用内联白色背景（深色主题刺眼）。
- **悬浮提示要有 ⓘ 标记**：凡是有 tooltip 的标签/胶囊，文字后面加「ⓘ」（如「日志阈值 ⓘ」「x 款在用 ⓘ」），用户能看出哪里可悬停；纯按钮的 tooltip 不用加。规则库「引用游戏」清单收进「x 款在用 ⓘ」的 tooltip，不要单独占一行。
- **描述文案统一**：规则描述不拼「只查…不递归子目录」这类尾巴（日志文件夹规则在设置行说明一次即可，`describe_rule` 已去掉 folders 参数）；标题式说法用「文件夹关键词映射」不用「文件夹部分映射」；描述行用「· 」分隔短句，句尾不加句号。
- `QLineEdit.end()` 在 PySide6 需要显式 bool 参数，按数字键可能抛异常 → 用 `setCursorPosition(len(text))`。
- `NumberStepper`：透明 `QLineEdit` 占满数值区，`_layout_editor` 由 `textChanged` 驱动，**单位由 `paintEvent` 紧跟文字绘制**并画 accent 高亮框；不要把单位画进 editor 背景。
- **别拿模块名当局部变量**：`except Exception as re` 会让整个函数里的 `re.sub(...)` 抛 `UnboundLocalError`（姊妹项目 v1.6.1 曾因此让所有 Release 更新全废）。可用 AST 静态检查守卫。

**测试与截图**
- `ThemedCombo.set_value()` / `ToggleSwitch.setChecked()` 测试时要传 `emit=True`；离屏 `exec()` 要打桩。
- 父窗口不 `show()` 时，子控件 `isVisible()` 恒为 `False`，别用它断言。
- **任何 UI 改动都要离屏完整构建一次 `MainWindow` 冒烟**，并把 `win._save_cfg` 打成 no-op，否则测试会写进真实配置。
- 截图前把 `core.APP_ID` 改成带 `.shot` 的值避免撞单实例；先 `THEME.set_mode("light")` + `refresh()` 再构造窗口（否则浅底配深字像没渲染）；离屏中文变方块时改用真实 `windows` 平台。

**业务与数据**
- 单实例 IPC 消息为 `{show, hidden, cli, req_id, wait}`（v1.7.12 加后两个）；二次启动的参数必须转交给已运行实例；退出统一走 `_shutdown()`，先取消并等待所有 worker。
- **CLI（v1.7.9；v1.7.12 改强制退出）**：`--check` / `--notify` / `--quit-after` / `--hidden`（别名 `--tray`/`--silent`/`--background`/`-t`）/ `--show` / `--help`。`--show` 只叫出窗口且优先于 hidden。**`quit_after` 现在强制生效**：转发给常驻实例时也保留，常驻实例完成那轮后退出；带 `--check`/`--notify` 的触发进程登记到 `win._cli_waiters`，在 `_complete_cli_round()` 回执 `{done,req_id}` 后才返回，让调用方用「进程退出」判断这步完成（旧版是秒退 + 剥掉 quit_after，链条会抢跑）。
- **推送模板（v1.7.12）**：`dingtalk.templates` 存四条正文模板；`get_notify_templates`/`set_notify_template` 读写，`render_notify_template` 按 `{占位符}` 替换动态清单。`Engine._render_notify()` 在模板与内置相同时直接返回内置文案，保证旧配置逐字不变；设置页 `NotifyTemplateDialog` 是二级窗口。
- 开机自启值名固定 `DailyChecker`；默认配置**不得**内置任何真实钉钉凭证。
  `autostart.current_value()` 会解析 Run 值里的程序路径：绝对路径对应的文件已不存在
  （程序被搬走/删掉）时按「未开启」处理，重新打开开关即写回当前 exe 路径。
- 规则页排序（`check.rules_sort` + `rules_unbound_first`）由 `MainWindow` 注入 `scan_items_provider=lambda: self.games`；改排序只调行顺序（`removeWidget` / `insertWidget`），**不重建行控件**。
- 规则库内置条目不允许删除（在用时）；`default_rule` 同时只有一条。
- `sort_items` 的 `cfg` 参数漏传是最常见的「排序不尊重手动状态」原因。

## 9. 构建与验证

```powershell
python -m PyInstaller DailyChecker.spec --noconfirm --clean
python app.py --check            # 命令行跑一轮，不发通知
```

- 打包产物在 `dist/`；`.gitignore` 排除 `config/`、`_test/`、`build/`、`dist/`、`*.log`、状态文件与开发截图。
- onerror 检查：`check.error_check`（游戏列表页顶部总开关）与 `check.error_check_map{游戏名: bool}`（每行行尾开关）是**与**关系，`core.game_error_check_enabled()` 是唯一判定入口；`Engine.scan_errors()` 在目录树命中后、`_resolve_game_name()` 之后按该判定过滤，关掉的游戏既不进 `found` 也不挂 `Game.error_flags`。总开关从设置页搬到 `GameListView`，设置页不再有 `err_toggle`；切换时主窗口即时清/重扫异常徽章，无错天数仍是下一轮 `run_check()` 统一算。
- 验证脚本放在 `_test/`（不入库），惯例按版本命名 `verify_dc_v<版本>.py`；核心逻辑改动后优先补纯 Python 断言，UI 改动再补离屏冒烟。
- 提交前确认：`config/config.json` 没被带上、没有真实凭证、版本号与 `core.APP_VERSION` 一致。

## 10. 改动自查清单

1. 判定 / 排序逻辑是否只在 `core.py` 改了一处，且所有调用方都传了 `cfg`？
2. 新增控件是否父级就绪后才 `show()`、内联样式是否带作用域？
3. 有没有在 Qt 槽里新增可能抛异常的代码？`crash.log` 是否干净？
4. 配置新增键是否同时补进 `load_config()` 的默认值，旧配置能否浅合并兼容？
5. 首页统计、关注列表、托盘角标、侧栏数字是否仍统一走 `home_attention_visible()` / `effective_failed()`？
6. 离屏构建 `MainWindow` 冒烟通过了吗？`_save_cfg` 打桩了吗？
7. onerror 开关的判定是否统一走 `game_error_check_enabled()`（总开关 AND 每行开关）？`scan_errors()` 过滤是否放在 `_resolve_game_name()` 之后？设置页是否不再重复放 `err_toggle`？
8. 工具栏新增控件后，是否在真实窗口宽度（约 950px）下截图确认不重叠？`GameListView` 顶部拆成「分类行 + 工具行」两个 H 布局，别再往同一行塞超过 6 个控件。

## 11. v1.7.13 全量核查补记

- **加签只能编码一次**：`quote_plus` 之后再交给 `urlencode` 会二次编码（`+` → `%252B`），钉钉只解一次 → `310000 sign not match`。签名片段保持未编码的 base64 原文，交给 `urlencode` 统一编码。
- **`rule_ext` 必须回退 `game.extension`**：内置规则的 `ext` 一律为空，若直接返回 `None` 就是不过滤，会把程序根目录下所有文件整读一遍（本意是「只读 `.log`」）。
- **按名字索引的配置表有一整套**：`rule_map` / `methods` / `file_targets` / `thresholds` / `threshold_enabled` / `error_check_map` / `folder_map` / `fixed_marks` / `manual_states` / `excluded` / `manual_order`。改名必须走 `rename_game()` 全表迁移，不要用 `add_game()` 新名字覆盖（旧条目会留下继续被检查）。
- **行的状态口径**：徽章与边框只能走 `effective_failed()`（`Game.eff_failed` 由 `MainWindow._annotate` 写入），不要直接看 `it.daily`，否则「手动标完成」在总览生效、在列表页不生效。
- **检查结束后必须重刷行**：`streak` / `suspicious` / `error_flags` 在全部 `item_ready` 之后才回写，扫描途中刷到的是旧值。
- **单实例转发要回执**：只要 `_cli_waiters` 非空，一轮结束就调 `_complete_cli_round()`（与 `--quit-after` 解耦），否则 `--check` 单发会等满 3600 秒。
- **配置写盘**：`save_config` 加 `_CFG_LOCK` + 按 pid 命名临时文件；`crash.log` 按异常位置 60 秒合并 + 1MB 轮转。

## 12. v1.7.14 补记：主题重刷与提示条

- **内联着色的控件必须整棵重刷**：`_label()` 用 `setStyleSheet` 写死颜色并记 `_fg_key`，`Card` 标题、`SettingRow` 标题、`Chip`、`ThemedCombo` 同理。各页的 `refresh_theme()` 只更新文字内容时，主题一切换就会残留旧配色（深→浅 = 白字压在浅卡片上）。现在 `pages.retint_subtree(root)` 统一处理：`_fg_key` 标签 → `Card.update()` → `SettingRow/SettingGroup/Chip/ThemedCombo.refresh_theme()`，`MethodsPages` / `GamesPage` / `DashboardView` 都调用它。新增页面若有内联着色，记得在 `refresh_theme()` 里调这个。
- **Toast 放右下角**：`widgets.Toast._place()` 是唯一的位置来源（`show_text()` 与 `MainWindow.resizeEvent()` 都调它）。放在底部正中会压住首页的排序下拉与列表末行文字；右下角只压住末行右侧的开关，且 2.6 秒淡出。
- **`onerror` 是内部名**：工具栏标签改成「错误检测」，判定逻辑仍走 `game_error_check_enabled()`（总开关 AND 每行开关），不要在新代码里再写中文以外的新叫法。
- 历史脚本断言要跟着行为走：`rule_ext` 自 v1.7.5 起回退 `game.extension`；`core.set_default_rule()` 是「同 id 再传一次即取消」的开关语义，测试里先清空再设。

## 13. v1.7.15 补记：未发现程序时判定失败

- 配置键 `check.fail_on_missing_root`（默认 `True`），读写走 `core.fail_on_missing_root()` / `core.missing_scan_roots()`；设置页「检查参数」里紧挨「扫描目录」。
- 触发条件写死在 `Engine.run_check()` 开头：**配了根目录、但一个都不存在**（`roots and not alive`）且选项开启。空列表不算——用户可能故意只用各游戏自己的目录。
- 触发时走 `Engine._mark_missing_root()`：`daily="failed"`、`detail=原因`、`scanned=True`，并照常 `on_item` / `on_progress`，这样列表行、统计、筛选、托盘角标全都按「未完成」走，不需要各处另写判断。
- 原因存在 `Engine.missing_root_reason`，`build_daily_message()` / `build_summary_message()` 会插在失败清单前；`_on_check_finished` 的 Toast 追加「（未发现程序根目录）」。
- **无错天数故意不动**（`update_streaks` 的 `all_games` 来自 `_maawork_dirs()`，根目录缺失时为空，天然不会清零）。别改成按失败清单清零：盘临时掉线会把连续天数抹掉。
- 回归：`_test/verify_dc_missing_root.py`（24 项：默认值、全缺/部分缺/空列表、选项开关、排除项、推送文案、设置页控件）。

## 14. v1.7.16 补记：程序存在性 / 自动同步 / 移除与恢复

- **逐程序判定**：`Game.program_exists` 在 `Engine.collect()` 里用 `core.program_missing(folder)` 算好；`run_check()` 只把这一款交给 `_mark_missing_program()`（`daily="failed"`、`detail="程序不存在：<dir>（请到…移除）"`），其余照常扫。`scan_item()` 开头也做一次同样的判断——改规则 / 加游戏走的是单款重扫，不能只靠 `run_check` 那次。
- **旧选项迁移**：默认键改成 `check.fail_on_missing_program`。`load_config()` 里必须在**合并 stored 之前**读 `stored_ck["fail_on_missing_root"]`，否则默认值里的新键已经把 False 盖掉了；`_migrate_missing_program()` 负责删旧键，`fail_on_missing_program()` 兜底兼容内存里只有旧键的配置。
- **通知**：`Engine.missing_programs` 是 `{名字: 目录}`；`build_daily_message()` / `build_summary_message()` 在失败行后加「（程序不存在）」，并另起一段列出名字 + 目录 + 处理入口。`missing_root_reason` 降级为提示（不再触发整轮失败）。
- **自动同步**：`core.sync_discovered_programs(cfg)` 用 `_iter_program_dirs()`（深度、排除、`_has_hit_subdir()` 容器判定，20000 目录上限）找程序；名字走 `resolve_folder_name()`。只在 `MainWindow.start_check()` 与保存「扫描目录」后调用，**不要**塞进 `_reload_games()`（会递归）。
- **移除 / 恢复**：`check.removed_games` 是 `{名字: 原目录}`（早期的列表格式由 `_removed_raw()` 兼容）。移除内置只记名；移除自定义同时删 `custom_games` 但保留目录以便恢复。`sync_discovered_programs()` 跳过 removed 里的名字——这是「手动删除」不被自动同步推翻的关键。`restore_game()` 对自定义程序会用记下的目录重新 `add_game()`。
- **界面**：`GameRuleRow.missing` 控制标红 + 「程序不存在」小标签；`GameRulesView.restore_btn` 仅在 `get_removed_games()` 非空时显示。`_on_check_finished()` 只在缺失集合变化时重建程序页，避免每轮丢滚动位置。

## 15. v1.7.17 补记：每日首次自动推送 / 手动按钮 / 界面收口

- **推送状态单独一个文件**：`core.notify_state_path()` → `<数据目录>/notify_state.json`，
  内容 `{last_date, last_time, last_source, last_count}`。不塞进 `config.json` 的原因：
  config 会被界面线程和检查线程整份改写，状态混在里面容易被旧快照覆盖；独立文件坏了
  删掉即恢复（`load_notify_state` 对损坏/缺失一律返回「今天没推过」，宁可多推一次，
  也不要因为坏文件把当天通知吞掉）。写入走 `_NOTIFY_LOCK` + 按 pid 命名临时文件 + 原子替换。
- **判定集中在 `core.plan_notify()`**：`(cli_mode, cli_notify, auto, cancelled, channels,
  already_today) → (send, source)`。规则：没开渠道 / 被停止 → 不发；命令行显式 `--notify`
  → 发且不受「今天已推过」限制（来源 `cli`）；其余 → 开关打开且今天没推过才发（来源 `auto`）。
  `_on_check_finished` 只调它，别再把条件散在 UI 里。
- **记账时机**：`mark_notified()` 只在「真的发出去了」时调用——
  - 钉钉：`NotifyWorker.done(ok, total)` 里 `ok > 0` 才记（全失败留机会给下一次检查重试）；
  - 系统通知：`_notify()` 返回是否真的弹出（没有托盘 = 没发），`_notify_win_sent` 控制；
  - 手动按钮与命令行都走 `send_notify(source=...)`，来源写进状态，界面据此显示「（手动）/（命令行）」。
- **界面**：首页右侧「发送通知」改为 `#tonal`（描边 + 字重，和主按钮区分）；今天推过时
  旁边出现 `QLabel#pushState` 胶囊「今日 09:12 已推送（自动）」。设置页该行改名
  「每天首次检查后自动发送」，说明随 关闭 / 今日已推 / 今天未推 三态变化。
- **窄窗口适配**（1020x660 是实际最小尺寸）：新增 `widgets.ElideLabel`（`minimumSizeHint`
  宽度为 0，按实际宽度算省略号，完整内容进 tooltip），替换游戏行副标题、规则名、规则全文；
  `ThemedCombo` 文字超宽改为省略号而不是硬裁半个汉字；「程序不存在」胶囊从游戏名后面
  挪到规则说明行。此前 1020 宽时游戏列表与两个规则页会横向溢出、右侧按钮被裁掉。
- **浅色主题不再用纯白**：`Palette.surface()` 浅色返回卡片色；亚克力 / Miuix 浅色的
  card 改为 `#FCFDFF` / `#FCFCFD`，莫奈改 `#FEFBFF`；开关滑块 `#FBFCFE`。
- **测试脚本必须隔离推送状态**：截图 / 审计会真的跑一轮检查，`_shot_pages.py`、
  `_audit_layout.py`、`_audit_buttons.py`、`_shot_settings_general.py` 都把
  `core.data_root` 指到临时目录，否则会在真实数据目录里写「今天已推送」。
- 回归：`_test/verify_dc_v1717.py`（状态文件 12 项 + `plan_notify` 10 组合 + 界面 15 项 +
  最小窗口 5 页无横向裁切）；`_audit_buttons` 全过、布局审计 1180x760 与 1020x660 均 0 越界。

## 16. v1.7.18 补记：程序不存在改为自动移除 / 退出前 flush 输入框

- **第 14 节的行为已被本次替换**：`fail_on_missing_program`（判失败）→
  `prune_missing_program`（自动从清单移除，默认 `True`）。判定入口 `core.prune_missing_program()`；
  `load_config()` 里**在合并 stored 之前**看磁盘上的 `prune_missing_program`，
  没有就依次回退 `fail_on_missing_program` → `fail_on_missing_root`，所以老配置里
  明确关掉过的保持关着；`_migrate_missing_program()` 负责写新键并删掉两代旧键。
- **引擎只判定、不改配置**：`run_check()` 把该删的名字放进 `result["pruned"]`，把
  环境问题跳过的放进 `result["skipped_missing"]`；真正 `core.remove_game()` + 写盘 +
  重建列表在 `MainWindow._on_check_finished()` 里做（主线程，UI 与配置一起变）。
  这样单款重扫（`scan_item()`）永远不会顺手清清单 —— 用户正在改规则时清单被删最难解释。
- **三道安全护栏**（缺一个就会出现「盘没挂上 / 目录指错 → 整份清单被清空」）：
  - `core.missing_program_guard(cfg)`：配了扫描根目录但一个都打不开 → 整轮不删；
  - `core._drive_alive(path)`：这一款所在盘符不可用 → 单个不删；
  - **大面积同时缺失**：`missing >= 5 且 >= 2/3`（v1.7.32 从 `>= 3/4` 收紧；20 款
    清单下需 ≥14 款缺失才拦，目录结构调整误删风险更低）→ 整轮不删（更像扫描目录
    指错，而不是用户把程序都删了）。阈值写在 `Engine.run_check()` 里，命中时
    `bulk_block` 文案进 `detail` 与通知。
  三者命中都走「本轮跳过未移除」，通知里单列并说明原因。
- **通知**：`Engine.pruned` / `Engine.skipped_missing` 与 `missing_programs` 一起喂给
  `Engine._missing_note_lines()`，分成「🧹 已自动移除」与「⚠️ 程序不存在（本轮跳过未移除）」两段；
  「全部完成」分支也要带上 `missing_root_reason`（否则群里只看到一片绿，其实是根目录没扫到）。
- **退出前 flush**：`SettingsPage._commit_ding/_commit_cache`、`FolderMapView._commit_log_folders`
  只写 cfg 不发信号；`MainWindow._flush_live_edits()` 在 `_shutdown()` 里 `_save_cfg()` 之前调用。
  这些框只在 `editingFinished` 保存，敲完直接关窗口（或托盘退出）焦点没离开就丢了。
  新增输入框请照这个模式补 `flush_edits()`。
- 回归：`_test/verify_dc_v1718.py`（17 项：端到端移除与恢复、环境问题不删、三处 flush）；
  `_test/verify_dc_programs.py` 按新语义重写（69 项，含内置程序必须用 `removed_games` 隔离，
  否则真机上少装的那一款会让「本轮移除」计数随机变）；`verify_dc_v173` 的
  「真实结果接管」改用真实存在的空目录（目录不存在现在不算失败）。

## 17. v1.7.20 补记：只读目录回落 / 调度墙钟补偿 / 托盘不可用降级

- **`config_dir()` 可写探测 + 缓存**：程序放进 Program Files、只读盘、网络盘或 U 盘拔出时，
  以前 `save_config()` 直接抛 `OSError`（Qt 槽里的异常只进 `crash.log`），用户的开关/规则/
  手动标记静默丢失。现在按「程序根目录 → `%APPDATA%\DailyChecker`」顺序写探针试可写，
  第一个成功的作为配置目录并记进 `_CONFIG_DIR_CACHE`。**改 `config_dir` 的测试脚本
  必须整体替换函数**（`core.config_dir = lambda: TMP`），设置缓存变量无效。
- **调度器改 60 秒粒度 + 墙钟比对**：`QTimer` 在系统休眠期间不推进，「一次性设满
  `interval_min*60000`」的写法会让合盖睡一晚的机器醒来后继续等剩余时间。现在
  `_apply_schedule()` 固定 `start(60_000)`，`_on_schedule_tick()` 用 `time.time()` 判断
  `now - _sched_last_run >= interval_min*60`；`start_check()` 开头统一记 `_sched_last_run`
  （手动 / 首检 / 自动三入口共用，避免「刚手动查完又被自动补一轮」）。时间回拨时
  差值为负 → 不触发，天然安全。
- **`closeEvent` 托盘降级**：`self.tray is not None` 不代表图标真的显示出来了。
  Server Core / 资源管理器异常重启期间 `QSystemTrayIcon.show()` 静默失败，旧逻辑仍
  `hide()` → 窗口彻底消失且没有图标入口。现在先判 `self.tray.isVisible()`，不可用时
  `showMinimized()` 退化成最小化到任务栏。
- 回归：`_test/verify_dc_v1720.py`（14 项：只读回落 + 缓存、60 秒间隔、跨休眠补检查、
  时间回拨不误触发、关闭开关不检查、`start_check` 重置计时与占用时不重置）。

## v1.7.21 补记

`Engine.load_error_state()` 读 `error_detect_state.json` 失败时，除了回默认字典，
先把坏文件复制成 `<原文件名>.corrupt`（与 `config.json` 的做法一致）。
连续无错天数是长期累积的徽章，静默归零又被下一轮写盘覆盖就无法恢复。
注意 `_state_path()` 由 `_cache_root()` 决定（可被 `check.cache_dir` 覆盖），
备份文件跟着状态文件走，不要写死程序根目录。

## v1.7.26 补记：坏状态与坏嵌套配置

- **状态文件逐字段归一**（`load_error_state`）：顶层非对象 → 按损坏处理（留 `.corrupt`
  后回默认）；`games` 只保留可 `int()` 的值并夹到 ≥0，`game_last_dates` 只保留非空字符串，
  `last_run_date` 非字符串置 `None`。`update_streaks` 与回填 streak 不再假设
  `self.state` / `games_state` 一定是 dict，累加前 `as_int` 兜底。
- **`check` 嵌套字段清洗**（`_sanitize_check_cfg`，在 `load_config()` 末尾调用）：
  对象型键 `thresholds / methods / rule_map / error_check_map / fixed_marks /
  manual_states / folder_map / file_targets` 写成非 dict 就 `pop`（回退默认）；
  列表型键 `excluded / custom_games / removed_games / log_folders /
  folder_map_removed / manual_order / target_folders / scan_dirs / default_methods`
  写成非 list/tuple 就 `pop`；`rules` 非 list（且非 None）`pop`；`rule_map` 值只留
  非空字符串，`methods` 值只留字符串或字符串列表，`custom_games` 只留 dict。
  **新增 dict / list 型 check 字段时要同步加进 `_CHECK_DICT_FIELDS` /
  `_CHECK_LIST_FIELDS`**，否则手改坏的配置仍可能让 getter 抛异常。
- getter 层再做一次直接防御：`get_threshold_mb / set_threshold_mb / get_scan_dirs /
  get_target_folders / get_excluded / get_folder_map / rule_id_for / rule_of /
  is_game_bound / _legacy_rule_id` 不假设嵌套字段类型正确（测试脚本直接构造
  未清洗 cfg 也不崩）。

## v1.7.27 补记：「程序不存在」关闭开关时明确通知

- 需求语义：`程序不存在时自动移除` 开关**开启**→ 程序不存在就自动从清单移除（通知里列出
  被移除的）；**关闭**→ 不移除，但要**通知程序不存在**。判定逻辑与通知频率都没动，只改
  文案措辞——原来关闭时通知里也有「⚠️ 程序不存在／本轮跳过未移除」，但措辞弱化成「跳过」，
  设置页又写「只标红保留、本轮跳过不判失败」，容易被当成静默处理。
- `Engine._missing_note_lines()` 用 `prune_missing_program(self.cfg)` 区分三种场景的措辞：
  已移除（`🧹 已自动移除`）、开关关闭未移除（`已关闭自动移除，未从清单移除`）、
  护栏拦截（`本轮未移除；盘符恢复后会继续检查`）。关闭时**逐条列出程序名 + 目录**。
- `app.py` 完成提示同理：开关关闭显示「N 款程序不存在（已通知）」，护栏拦截显示「本轮未移除」，
  别混成一句「跳过」。新增/调整「程序不存在」相关文案时，这三处（设置页 / 通知片段 /
  toast）要一起改，保持一致。

## v1.7.28 补记：已自动移除的程序不再通知

- 用户后续要求收紧：**自动移除的程序彻底静默**——推送通知与界面 toast 都不再出现。
  `_missing_note_lines()` 只保留「没被移除」的 skipped 段（用 `set(self.pruned or ())`
  从 miss 里排除已移除的）；`self.pruned` 仍照常用于实际移除动作（app.py 1007-1011），
  只是不再进通知。清单变化仍可在「判定规则 → 程序检查规则」页查到并恢复。
- `app.py` toast 由 `if pruned ... elif skipped` 改为只 `if skipped`：**必须用独立判断，
  不能用 elif**——否则「部分自动移除 + 部分护栏未移除」时 skipped 被 pruned 的分支吃掉，
  未移除的提醒就漏报了。
- 三处文案（设置页 / 通知片段 / toast）已同步为「移除不通知、未移除才通知」。以后改这条
  规则仍要三处一起对，别只改一处。

## v1.7.29 补记：GBK 大日志尾部漏判修复

- **问题**：`_contains_gbk()` 原实现只读文件**头部 2MB**（`f.read(2 * 1024 * 1024)`）做
  GBK 解码查找。自动化程序日志通常把最新状态追加在文件末尾，超过 2MB 的 GBK 日志、关键字
  在尾部时（`keyword` / `keyword_today` 判定）会漏判——已完成的游戏被误判成未完成。
  UTF-8 通道（`_file_contains`）是全文件分块扫，两个通道行为不对称。
- **修复**：`_contains_gbk()` 改为与 `_file_contains()` 对称的**全文件分块扫描**，
  每块 256KB + **4 字节跨块重叠**（GB18030 最长单字 4 字节，防跨块截断），
  gb18030 / gbk / utf-8-sig 三种编码逐块尝试（`errors="replace"` 容忍半截字符）。
- **判定路径**：`_search_in_files()` 的 UTF-8 字节命中失败后兜底调 `_contains_gbk()`，
  因此超大 GBK 日志现在能正确判定完成；扫描循环本身对单文件异常 continue，不受影响。
- **验证**：第 11 轮验证脚本构造 3MB GBK 尾部关键字 / 跨 256KB 块边界关键字 / 短文件 /
  UTF-8 日志，20 项断言全绿；第 15 轮全量回归再补该修复的回归断言（22 项全绿）。

## v1.7.30 补记：日志/缓存保留 7 天清理

- **`cleanup_runtime(keep_days=7)`**（core.py，`config_path()` 之后）：启动时由
  `MainWindow.__init__` 调一次，清扫运行期累积的垃圾文件。
- **删什么**：`crash.log.1/.2/.3` 轮转（超过 7 天没再写）、配置目录下
  `*.tmp` 原子写残留（按 mtime 超 7 天）。
- **绝不删什么（数据安全红线）**：`error_detect_state.json`（无错天数）、
  `notify_state.json`（推送记录）、`config.json`、规则库——它们可能几天不被写，
  mtime 判定会把它们误判成「没用了」；这是设计上刻意避开活跃状态文件的边界。
- **crash.log 600 行封顶**：`_excepthook` 追加写后无条件 `readlines` 截断
  （1MB 轮转 + 60 秒折叠只挡同位置刷屏，不同位置轮流异常仍会无限累积）。
  注意**不能用字节数估算行数**——短异常行 600 行只有几 KB，字节预检会漏截，
  所以必须无条件读、按真实行数截断（异常是低频事件，全量读开销可忽略）。
- 细节：`_RUNTIME_KEEP_DAYS = 7` 常量；清理函数返回删除文件数（测试用）。

## v1.10.6 补记：链级接力与 01~04 链导入

- **链级配置**：`config.json` 中每条链新增 `pre_action` / `post_action` 两个 dict；`automation.relay` 段存 `enabled` / `flag_dir` / `countdown_seconds`（默认 10）。`ChainRunner.run()` 在步骤前执行 `pre_action` 等待（可取消，发 `pre_action` 事件），summary 回传 `post_action`；GUI 侧 `_auto_post_action(summary)` 在通知后执行链级结束后操作，CLI 直跑由 `automation.main()` 执行。链级结束后操作优先于全局 `action_done`。
- **标记与电源**：标记沿用 `D:\Application\Automate\Cache\next_chain_XX.flag`，`read_flag()` 只认内容有效的首行链名，损坏文件直接跳过（不回退文件名，避免误启动）。`execute_post_action()` 中 `reboot` / `shutdown` 先清标记再执行 `shutdown /r|s /f /t 0`；`next_chain` 只写标记；`next_chain_reboot` 写标记并立即重启。
- **首次入口与自启**：新增 `--run-chain <链名>`，计划任务「启动自动化」改为 `DailyChecker.exe --run-chain 01 --quit-after --hidden`；HKCU Run 自启（`autostart.py`，命令 `--tray`）启动后 `_boot_relay_check()` 检测标记并弹 `RelayDialog`；`_prompt_relay()` 在成功触发或取消时均清标记。`app.py` 的 `start_automation_by_name()` 统一手动/定时/计划任务/接力四条路径。
- **01~04 导入**：10 个辅助脚本位于 `config/automation_scripts/`，共 53 步；参考链的 5 个重启/闸门脚本由链级配置替代，03 链中段「判断4点」转为 `wait` 步骤（`args="04:00"`, `wait_past="immediate"`）。`ScriptStep.wait_past` 新增（默认 `tomorrow` 兼容旧行为，`immediate` 用于参考链时间闸门；`wait_step_desc` / `wait_step_deadline` 用 `getattr` 兼容旧 stub）。04 链「日常检查」步骤去掉 `--quit-after` 并清空 `process_name`，避免转发给常驻托盘时把自身进程关闭。
- **验证**：`_test/verify_dc_v19106.py` 81 项全过；旧测试 `v19104` 的「SettingsDialog 分组卡」断言随新增「重启后接力」卡更新为 3；其余 v1.10.5 及更早回归全过。

## v1.10.7 补记：自动化界面拆分与大卡片步骤编排

- **导航**：`app.py` 侧栏「自动化」改为可展开一级项（`chevron=True`），二级项 `chains` / `programs` / `logs`；`PAGE_INDEX` 扩展为 10 页（chains=5, programs=6, logs=7, queue=8, settings=9，保留 `automation`→5 别名）。`_on_nav("automation")` 切换展开/收起并回到 `_last_auto_key`，子项点击均自动展开二级菜单，二级高亮时一级 `nav_auto.active=False`；快捷键 Ctrl+5 / Ctrl+7 / Ctrl+8。
- **事件接线**：`_on_auto_event` 的 `append_log` 改接 `page_logs`；`refresh_program_records` 改接 `page_programs`；`_reload_games` 末尾改调 `page_programs.reload()`；`page_auto` / `page_programs` 的 `open_logs_requested` 跳 `_on_nav("logs")`；`_apply_theme` 刷新三页。内部原先 `_on_nav("automation")` 全部改为 `_on_nav("chains")`，避免触发一级项收起分支。
- **拆分**：`AutomationPage` 移除 `tab_seg` / `stack` / `log_box` / `log_card` / `_prog_*`；程序库迁至 `programs_page.py`，运行日志迁至 `automation_log_page.py`。`ProgramRow` / `_ProgramDialog` / `_ProgImportDialog` 等基础控件仍留在 `automation_page.py` 供复用，避免循环导入。
- **大卡片与拖拽**：`StepCard` 顶部行含 `_StepGripBtn`（`GLYPH["grip"]`=\uE701）、34px 序号圆点、15px 名称、类型徽标、28px 图标按钮与启停开关；第二行命令/路径 + 参数胶囊；第三行判定/超时/完成后运行 + 状态徽标；`paintEvent` 画时间轴竖线与拖拽插入指示线。拖拽采用 Qt `QDrag` + `QMimeData("dc-step:<index>")`，`_drop_step()` 经 `QTimer.singleShot(0, self.reload)` 延迟重建，避免 `QDrag.exec()` 期间销毁源卡片；纯排序逻辑 `_reorder_step(src, target, before)` 可独立测试。
- **日志页**：`reload_files()` 默认聚焦当天日志（用户点选历史文件不受影响），`append_log()` 在 `_current_file` 为空（无历史文件）时也显示实时日志并清除空态提示；`ToggleSwitch.setChecked` 默认不发信号，过滤测试需传 `emit=True`。
- **验证**：`_test/verify_dc_v19107.py` 70 项全过；旧回归中依赖旧页内分页/日志框/26px 图标按钮的断言已同步更新，全套 14 套回归通过。

## v1.10.8 补记：游戏进程判定、超时继续、重试与 cmd 启动

- **根因与修复**：01 链 01:17 失败是引擎只按启动器进程退出判定（迁移时 `finish` 统一成 `exit`），MFAA 任务结束后 `MFAAvalonia.exe` 仍驻留，被 17 分钟上限判失败。现 `ScriptStep` 新增 `game_process_name` / `script_process_name` / `kill_script_after_done` / `kill_game_after_done` / `use_cmd` / `retry_count` / `retry_delay_seconds`；`FINISH_CHOICES = ("script_closed","game_closed","game_or_script_closed","window","log","fixed")`（v1.10.19 删除 exit；`migrate_finish_v11019` 把旧 exit/pid → script_closed，from_dict 非法值回退 script_closed），`FINISH_HINT` 为弹窗提示。`GAME_DWELL_SECONDS=5` 让游戏关闭判定需先观测到运行且至少驻留 5 秒，防残留进程误判。
- **进程工具**：`process_table()`（Toolhelp32 快照 pid/ppid/exe）、`_descendant_pids()`、`_safe_pids()`（剔除本进程与祖先进程）、`_running_names()`、`kill_by_names()`（按 pid `taskkill /F /T`，不误杀引擎宿主）；`ChainRunner._script_alive()` 用「启动进程存活或其后代中出现脚本进程名」判断，适配 OneDragon 启动器 → python 子进程、MFAA 常驻等情况；`_kill_script()` 同理只杀进程树/后代，避免误杀常驻 `DailyChecker.exe`。
- **超时语义**：`_run_step()` 返回 `(ok, detail, timed_out)`；超时走 `_cleanup_all()` 后返回 `(True, "超时（X 分钟）已强制结束并继续", True)`，`run()` 落盘状态 `timeout` 并继续后续步骤；`resume_index()` 把 `done/timeout/skipped` 视为已处理。取消时 `_cleanup_all()` 清理脚本与游戏并保留 `pending` 断点。
- **步骤间隔与重试**：`automation_cfg` 新增 `step_delay_seconds`（默认 10，`step_delay_seconds(cfg)` 夹取 0..600），`AutomationWorker` 透传给 `ChainRunner(step_delay=...)`；`run()` 每步完成后可被停止地等待间隔。失败重试包裹在 `run()` 的步骤循环里（`_run_step` 失败且未取消才重试）。
- **cmd 启动**：`ChainRunner._popen_arg()` 对 `use_cmd and type=="exe"` 生成 `cmd.exe /d /s /c "<list2cmdline(cmd)>"` 字符串交给 Popen，并采集 stdout/stderr；程序生命周期与直接启动一致（cmd 等待 GUI 程序退出），判定与清理不变。日志 `_cmd_desc()` 改为完整命令行（Python 步骤含脚本路径）；Python/bat/cmd 步骤输出带 `[输出]` 写入日志。
- **从本步开始**：`StepCard.btn_play`（`GLYPH["play"]`=\uE768）→ `run_from` → `AutomationPage.run_from_requested(int)` → `MainWindow.start_automation(start_index=...)` → `AutomationWorker`/`ChainRunner(start_index=...)`；`start_index>0` 时前面步骤记 `skipped` 并跳过链启动前等待；`_run_from_step` 运行中忽略；`_on_auto_done` 的 CLI 退出逻辑不变。
- **界面**：`StepDialog` 表单包进 `form_scroll` 滚动区（`maximumHeight` 按屏幕可用高度计算，错误提示与底部按钮留在滚动区外）；超时上限改为秒（`spin_timeout` 0..86400、step 5，写回 `timeout_minutes = 秒/60`）；新增 `finish_hint`、`spin_retry`、`spin_retry_delay`、`chk_kill_script`、`chk_kill_game`、`chk_cmd` 并接入 `_sync_finish` / `_sync_type`；`step_gap` 控件加入 `AutomationSettingsDialog`；`StepCard` 展示新判定/清理/重试/cmd 与 `timeout` 黄色徽标。
- **配置迁移**：部署 `config.json` 的 01~04 链按参考 yml 顺序对齐（按显示名 + 程序路径，跳过参考里已被链级设置替代的判断/重启脚本）回填判定、游戏/脚本进程名、清理开关、超时（秒/60）与检测到的启动参数；`automation.step_delay_seconds=10`；备份 `config.json.before-v19108.bak`。
- **验证**：`_test/verify_dc_v19108.py` 151 项全过（模型/进程工具/判定/超时继续/清理/间隔/重试/cmd/从中间步开始/续跑索引/部署配置/StepDialog/StepCard/设置弹窗/Worker）；`verify_dc_v191.py` 超时控件断言改按秒（900/1800），`verify_dc_v19106.py` 版本断言改为 `>= 1.10.6`；全套 15 套回归通过。真实平台截图复查：脚本链页、步骤弹窗（顶部与滚动到底部）、设置弹窗。

## v1.10.9 补记：启动秒退识别与子进程环境加固

- **启动秒退识别**：`ChainRunner._proc_lifetime()` 通过 Popen 句柄 `GetProcessTimes` 取启动进程真实存活秒数（取不到用轮询时长兜底）；`_script_exit_result()` 统一脚本/游戏退出判定的结论——`rc != 0` 且存活 `< STARTUP_FAIL_SECONDS(1.5s)` → `("fail", "启动后立即退出（返回码 X）")`，`rc == 0` 或跑过 1.5 秒后退出 → `("done", ...)`（保持 ScriptChainer 不看返回码的语义）；`game_closed` / `game_or_script_closed` 在脚本秒退且从未见过游戏时同样判启动失败；`game_or_script_closed` 脚本先退（即便游戏仍在）按脚本退出完成。`_run_step` 首轮即记录 `proc_rc`，每轮算 `lifetime`。
- **完整路径跟踪与清理**：`_norm_win_path()` / `_proc_image_path(pid)`（OpenProcess(0x1000)+QueryFullProcessImageNameW）/ `_pids_by_exe_path(path, exclude)`；`_script_alive` = 启动进程存活 ∪ 后代中匹配目标映像名/script_process_name ∪ 同完整路径进程（排除启动前 baseline 与本进程树）；`_kill_script` 同步清理后代与同路径进程；`_run_step` 在 Popen 前把同路径已有 PID 记到 `self._baseline_pids`。
- **子进程环境**：`_child_env()` 复制 os.environ 后剥离 `_PYI_ARCHIVE_FILE` / `_PYI_PARENT_PROCESS_LEVEL` / `_MEIPASS2` / `PYSIDE6_OPTION_PYTHON_ENUM`，剥离指向 `core.app_dir()` 的 `QT_PLUGIN_PATH` / `QML2_IMPORT_PATH` / `QT_QPA_PLATFORM_PLUGIN_PATH`，清理 `PYTHONPATH` 与 `PATH` 中的沙箱 shim（`sandbox-center-runtime-kit`）及打包目录段；`_run_step` / `_launch_post` / `launch_program` 的 Popen 均传 `env=_child_env()`。
- **文案与脚本**：超时日志/返回值改用 `timeout_desc(step.timeout_minutes)`（「3 秒」不再显示「0 分钟」）；部署脚本 `config/automation_scripts/关闭.py` 的 `taskkill` 改为 `stdout/stderr=DEVNULL` + `CREATE_NO_WINDOW`，消除 UTF-8 环境按 GBK 解码 taskkill 输出产生的 `UnicodeDecodeError` 线程堆栈。
- **排查结论**：v1.10.8 部署后 08:33 恢复运行仍在第 3~5 步秒判完成、第 6 步返回码 5，复现确认是当时用于测试的实例由接口沙箱环境拉起，沙箱会拦截/终止其后续子进程（同样环境下 Python 子进程均以返回码 5 秒退）；改用计划任务（干净环境）启动同一实例后，Python / cmd / 记事本均正常工作。本版把这类秒退显式判失败，避免静默跳过步骤；01 链断点已回退到「前两步完成、其余待运行」，可从第 3 步继续，部署配置已清除诊断链（仅保留 01~04）。
- **验证**：`_test/verify_dc_v19109.py` 37 项全过；`_test/verify_dc_v19108.py` 的 `script_closed` 返回码断言更新为「跑过之后非 0 仍完成 / 秒退非 0 判启动失败」，152 项全过；全套 16 套回归通过。

## v1.10.21 补记：队列结束收尾补全 + 队列执行页紧凑样张

- **队列结束清理缺口**：v1.10.19 的 `_complete` 只调 `_close_task_game`，不结束脚本进程（仅超时/用户停止才 `_kill` 进程树）；4 个 PC 端 MFA 去掉 `--quit-after-run` 后脚本常驻。v1.10.21 新增 `QueueRunner._close_task_script(slot)`：按 `slot["proc"].poll()` 与系统进程快照判断存活，只强杀本次启动的 PID 及其子孙（`_pids_with_descendants`），不误杀并发的同名脚本实例；残留写 WARN，成功写「已关闭脚本进程（PID=…）」。`_complete` 与 `_stop` 统一先关脚本再关游戏，`_stop` 不再单独 `_kill`（避免重复杀）。
- **MuMu 设备关停核验**：`automation.mumu_device_state(manager, index)` 调 `MuMuManager info --vmindex N` 解析 JSON（`is_process_started` / `is_android_started` / `name`）；`shutdown_mumu_device()` 改为 `control --vmindex N shutdown` 后轮询状态确认停止，未停稳重试一次；`_close_task_game()` 记录「已关闭 MuMu 设备：多开号 N」/ 失败 WARN / 找不到管理器 WARN，不再静默吞异常。
- **队列页 UI 样张**：`queue_page.py` 新增 `_compact_btn()`（28px 高工具栏按钮，保留「从程序库导入」「预览执行」等原有文案以兼容语义）；`QueueItemCard` 从 5 行压到 2 行（可执行）/ 3 行（不可执行），主行含序号/名称/标签/状态与原因/操作按钮/开关，次行左路径（`ElideLabel`）+ 右排期运行记录（一行，tooltip 完整），仅不可执行时显示第三行原因；`QueuePage` 移除常驻静态说明行（移入 `summary_lbl` tooltip），`status_lbl` 由 `set_status()` 按需显示。此页作为全应用统一重做的风格基准，其余页面待用户确认后铺开。
- **验证**：`_test/verify_dc_v19121.py` 21 项全过；`verify_dc_v190_queue_window.py` / `verify_dc_v190_scheduler.py` 在假 proc 场景下仍要求 `_stop` 触发 `_kill`，`_close_task_script` 因此兼容 `proc.poll() is None` 但快照暂不可见的情形；`verify_dc_v19108.py` 适配 4 个 PC MFA 的 `-i "日常任务"` 参数；`verify_dc_v191.py` 适配卡片信息合并单行；全套 27 套回归通过。

## v1.10.23 补记：自动化通知升级 + 侧栏默认展开 + 逻辑核查修复

- **自动化通知（队列 + 脚本链）**：`automation.notify` 新增 `dingtalk_source`（`daily` 沿用 `cfg.dingtalk` / `custom` 用 `automation.notify.webhook/secret`）与 `step_template`；`DEFAULT_NOTIFY_TEMPLATE` 改为 `【{来源}】{名称} · {状态}` + 起止时间/总用时 + 结果详情。`app.py` 新增 `AutoNotifySender`（daemon 线程 + 队列顺序发钉钉，替代旧 `_auto_notify` 局部 `TestDingWorker`；旧实现无线程引用有 QThread 被回收风险）。`_on_auto_event` 在步骤 `done/failed/timeout` 时调用 `_auto_notify_chain_step`；`_on_queue_event` 在任务最终状态（非 pending、非「未执行」）调用 `_auto_notify_queue_step`；`_on_queue_done` 调用 `_auto_notify_queue_summary`。单步只发钉钉；汇总发钉钉 + 可选 Windows 系统通知。`ChainRunner` 步骤事件补 `name/elapsed/attempts`。`migrate_notify_v11023`：未配置过通知时默认开启（enabled=True、daily、windows_toast=True）；已有配置只补新键，旧默认汇总模板升级、自定义模板/开关不动。CLI 队列/单跑链退出前 `_after_auto_notify_drain` 等待发送队列排空（最长 8 秒，无待发立即继续）。设置弹窗改名「自动化设置（定时 / 接力 / 通知）」，通知卡片上移并置于滚动区，新增钉钉来源切换、单步模板（双栏）。
- **侧栏与队列页**：`app.py` 初始化改为 `_set_methods_expanded(True)` / `_set_auto_expanded(True)`；`_on_nav` 在组外点一级项直接进入上次子页，组内点一级项收起/展开，收起且仍在该组子页时一级项保持高亮（`_highlight_collapsed_group`）。`queue_page.QueueItemCard` 编辑按钮修回 `GLYPH["edit"]`。
- **逻辑核查修复**：`queue_engine.build_execution_plan` 的日志检查补跑资格（`extra_retry_date`）改为通过标签筛选后才落盘消耗（旧实现按其它标签筛选跑一轮会提前用掉当天补跑资格）；`core.migrate_check_rules_v11022` 关键字/范围/名称说明分开判断，仅升级旧默认值，不覆盖自定义名称/说明/范围；`_auto_notify` / `_auto_notify_queue_summary` 对 `fatal` 异常补「运行异常」详情行。
- **验证**：`_test/verify_dc_v19123.py` 60 项全过；`verify_dc_v19101.py`（40 项）适配新通知实现与 daily/custom 来源、`verify_dc_v19107.py`（72 项）适配侧栏默认展开；全套 27 套回归通过。

## v1.10.24 补记：结束后自动退出 + 运行中热加入 + 执行窗口重做 + 多开设备定位修正

- **结束后自动退出**：`queue_engine.DEFAULT_SETTINGS` 新增 `quit_after_run=True`（`sanitize_queue` 白名单同步）；`queue_page.GlobalSettingsDialog` 新增「队列执行结束后自动退出程序」开关（`sw_quit_after`）。`app.MainWindow._on_queue_done` 在非 CLI 序列、非 `cli` 触发、未在退出流程中且开关开启时，经 `_after_auto_notify_drain`（等待钉钉通知排空，最长 8 秒）后延迟 300ms 调 `quit_app()`；新增 `_queue_quit_after_run(status)` 集中判断条件。CLI `--run-queue` / `--quit-after` 原有流程不变。
- **进程树清理加固**：`queue_engine.KILL_WAIT_SECONDS=2.5`、`QueueRunner._wait_tree_gone(tree, timeout)` 轮询 `_process_snapshot()` 直到 PID 从系统进程表消失；`_close_task_script` 无论主进程是否存活都按 `_pids_with_descendants` 展开后代（父退出后子进程的 ppid 仍可关联），先 `taskkill /T /F` 杀主进程再补杀后代，等待后仍有残留（主进程或后代）再补杀一轮，两轮后仍在才写 WARN。
- **运行中热加入**：`build_execution_plan(..., exclude_ids=None)` 跳过已入列任务（在补跑资格消耗之前跳过，不消耗 `extra_retry_date`）。`QueueRunner` 新增 `_inbox` / `_inbox_lock` / `_finished`：`add_entries(entries)` 线程安全投递，结束后返回 False；主循环每拍 `_drain_inbox()` 合并去重（按 `item_id`）后入 `entries`/`pending` 并写 `last_run`、发 `kind="plan"` 事件（`entries` + `added`），空档判定前再收一次避免漏掉恰好在结束时到达的任务。`app.QueueWorker` 构造时即建 `runner`，`run()` 只重绑 `_emit`，暴露 `add_entries()`。`MainWindow` 新增 `_queue_tag_filter` / `_queue_known_ids` / `_queue_replan_timer`（30s）与 `_start_queue_watch` / `_stop_queue_watch` / `_hot_add_from_plan()`：运行中 `_on_queue_cfg_changed` 立即重估并热加入，定时器每 30 秒按刷新时间重估；`_on_queue_event` 处理 `plan` 事件（刷新执行窗口、通知序号与总数、队列页状态提示）。`QueuePage._sync_buttons` 运行中放开新增/标签/导入/筛选与卡片操作，仅禁用预览与全局设置。
- **执行窗口重做**：`queue_window.py` 重写为紧凑风格（顶栏一行标题/状态/「显示已完成」/停止；`SlotCard` 收紧为 3 行信息；新增 `_kind_badge`、`_PlanRow`、`_EntryRow`；`begin_run(entries, run_id, trigger)` / `apply_event` 支持 `plan`/`entry`/`run_start`/`run_done`/`log`，待执行列表实时重建与空占位切换）；`chain_window.py` 重写为紧凑风格（`_StepRow` 28px 高带序号，当前步骤整行强调底色，`_steps_panel` 圆角面板 + 滚动，`begin_run(chain)` / `apply_event` / `append_log` / `run_done`；保留 `title_lbl` 等旧属性供测试引用）。
- **多开设备定位**：`automation._mumu_index_of_instance` 优先级改为 `AdbDevice.Config` 的 `extras.mumu.index` → `EmulatorConfig` 的 `-v N` → `AdbSerial` 端口（`16384 + 32×N`，整除时）→ `EmulatorMultiInstanceNumber` 兜底；`_mumu_manager_of_instance` 候选顺序改为 `AdbDevice.Config` 的 `mumu.path`（`nx_main` / `shell` / 根目录）→ `AdbDevice.AdbPath` 同目录 → 顶层 `AdbPath` 同目录 → `SoftwarePath` 目录（含 `shell` / `nx_main`），兼容 MuMu v4 与 v5。
- **验证**：`_test/verify_dc_v19124.py` 43 项全过；适配 `v190_queue_page`、`v190_queue_window`、`v191`、`v19101`、`v19107`、`v19108`、`v19117`、`v19119`、`v19120` 等既有断言（执行窗口新结构、默认退出开关、全量热加入字段等）；全套回归通过。

## v1.10.25 补记：整轮汇总开关 + 等待刷新点 + 结束后自动检查日志与自动重跑

- **汇总通知开关**：`automation.notify_cfg` 新增 `summary_enabled`（默认 True）；`migrate_notify_v11023` 空配置初始化带 `summary_enabled=True`，已有配置缺该字段时补 True（不覆盖已有的 False）。`app._auto_notify`（脚本链汇总）与 `app._auto_notify_queue_summary`（队列汇总）在 `enabled` 之后增加 `summary_enabled` 判断——关闭时钉钉汇总与 `windows_toast` 均不发；`_auto_notify_step` / `_auto_notify_queue_step`（每步 / 每任务单条钉钉）保持不变。`AutomationSettingsDialog` 新增 `sw_summary`（「整轮结束后发送汇总通知」），`_sync_notify` 中 `sum_on = on and sw_summary` 控制 `sw_win_toast` / `ed_template`；`accept` 写回 `nf["summary_enabled"]`。
- **等待刷新点**：`queue_engine.next_refresh_point(now, hhmm)` 返回下一次尚未到达的刷新点（今天未到→今天，否则→明天，按本地日期用 `mktime(tm_mday+1)` 归一化）；`refresh_wait_candidates(cfg, now, tag_ids, check_states)` 返回「本周期已完成 / 本周期已执行过」且下一次刷新点仍在**当天**的启用任务（带 `item_id/name/kind/refresh_time/next_ts`，按 `next_ts` 升序；排除停用/无路径/程序库缺失/标签不匹配/已被补跑资格覆盖的）。`MainWindow` 新增 `_queue_waiting/_queue_wait_items/_queue_wait_until/_queue_wait_timer(1s)`：
  - `start_queue` 在 `entries` 为空且非 CLI 时调用 `refresh_wait_candidates`，有候选则 `_begin_queue_wait` 并返回 True（不报错、不退出）；`_begin_queue_wait` 让队列页保持 `set_running(True)`、执行窗口 `begin_wait(waits, label)`、写调度日志、启动等待定时器；
  - `_on_queue_wait_tick` 每秒更新页面倒计时状态，到 `_queue_wait_until` 调 `_queue_resume_from_wait()`：重新 `build_execution_plan`，有可执行任务则 `_begin_queue_round(...)`（触发 `begin_run` 与 `QueueWorker`），否则重新取等待候选更新等待，没有候选则 `_end_queue_wait`（页面退出运行态、窗口 `end_wait`）；
  - 等待期间 `_on_queue_cfg_changed` 走 `_queue_wait_replan()`（有可执行任务立即开跑，否则刷新或结束等待）；`stop_queue` 优先处理等待态调 `_end_queue_wait`；平台 `_begin_queue_round` 抽出原 `start_queue` 的建窗/写通知序号/启动 worker 逻辑供正常、等待到点、编辑重估、自动重跑复用。
  - `QueueExecWindow` 新增等待态：`_waiting/_wait_items/_wait_until/_wait_label/_wait_ph`、`begin_wait/update_wait/end_wait`、`_wait_placeholder_text`；`_rebuild_slots` 显示等待倒计时占位，`_rebuild_pending` 列出等待任务（`_PlanRow`，状态「等待刷新」），`_update_summary_status` / `_tick` 每秒更新，`closeEvent` 等待态确认文案改为取消等待；`begin_run` / `load_last_run` / `run_done` 清除等待态。
- **结束后自动检查日志并自动重跑**：
  - 设置与状态：`DEFAULT_SETTINGS["auto_rerun"]=True`、`sanitize_queue` 同步、`GlobalSettingsDialog` 新增 `sw_auto_rerun`；`queue_state` 每项新增 `auto_rerun_date`（`_sanitize_state` / `item_state` 默认与读写，`set_item_state` 自动保留）。
  - `build_execution_plan(..., force_ids=None)`：`force_ids` 中任务若 `judge_executable` 因「本周期已完成 / 本周期已执行过」不可执行则强制加入（`auto_rerun=True`、detail「日志检查未完成 · 自动重跑」）；停用/无路径/程序库缺失/标签不满足仍跳过；`exclude_ids` 优先于 `force_ids`；强制任务不触发 `extra_retry_date` 消耗。
  - `auto_rerun_item_ids(cfg, entries, failed_games)`：只取本轮实际执行过（status done/failed/timeout、非「未执行」、有 `started_at`/`attempt`/`elapsed_sec`）且队列项仍存在的条目，按任务名 / 关联程序名 / 程序库条目名匹配失败列表（复用 `_check_failed_for`）。
  - `app._on_queue_done` 拆分：保留本轮状态文案、toast、汇总通知、执行窗 `run_done`，不再直接退出/CLI 收尾，改为 `_queue_after_round(summary)`。`_queue_after_round` 保存 `_queue_last_entries/_queue_last_round_status`；当 `status != "stopped"`、`auto_rerun` 开启且本轮有已执行条目时进入 `_queue_post_state="checking"`，页面保持运行态并 120ms 后 `_start_queue_post_check()`；否则 `_finalize_queue_session(status)`。`_finalize_queue_session` 统一做 `page_queue.set_running(False)`、CLI（`_cli_seq_active` → `_complete_cli_round`，失败记 `_cli_exit_code=1`）或手动 `quit_after_run`（经 `_after_auto_notify_drain` 排空通知后退出）。
  - 静默检查：`start_check(silent, post_check=False)` 增加 `post_check` 参数，写 `_check_post`；忙时（post）300ms 后重试，启动异常时（post）直接 `_queue_post_check_done({"fatal": ...})` 不触发 CLI 收尾。`_on_check_finished` 顶部捕获 `post` 并复位 `_check_post`；取消/fatal 分支（post）直接交给 `_queue_post_check_done`；正常路径 post 时 `should_notify=False`（不发日常检查通知，但仍更新页面/历史），末尾调用 `_queue_post_check_done(result)` 并 return（不走 `_complete_cli_round`）。
  - `_queue_post_check_done(result)`：检查取消/出错→不重跑收尾；`failed` 为空→不重跑收尾；`auto_rerun_item_ids` 得到候选后过滤 `auto_rerun_date == 今天` 的任务（每任务每天 1 次），无资格时写明「已自动重跑过 / 无对应已执行队列任务 / 已不可执行」并收尾；有资格时用 `build_execution_plan(tag_ids=原标签筛选, exclude_ids=非候选全集, force_ids=候选)` 生成强制重跑条目，先把 `auto_rerun_date=今天` 落盘到 queue_state，再 `_begin_queue_round(条目, 标签筛选, 原 trigger, status_text="日志检查发现 N 项未完成，自动重跑 M 项…")`；新轮次照常支持热加入、结束通知与下一轮自动检查。`stop_queue` 在 `_queue_post_state=="checking"` 时取消自动重跑并按 `stopped` 收尾；`_shutdown` 停止等待定时器并清空等待/检查态；`_on_queue_cfg_changed` 等待态优先走 `_queue_wait_replan`，否则运行态走热加入。CLI `_advance_cli_sequence` 的 `run_queue` 步：若界面在等待刷新点则先 `_end_queue_wait` 由 CLI 接管；`_queue_post_state != "idle"` 时重插该步等待当前队列收尾后再执行。
- **验证**：`_test/verify_dc_v19125.py` 74 项全过（汇总开关配置/迁移/弹窗/发送接线；`next_refresh_point`、`refresh_wait_candidates` 排序/筛选/跨天排除与执行窗口等待态；MainWindow 等待→到点开跑/取消/编辑重估；自动重跑状态字段、force/exclude、日志映射、执行窗口等待态、自动重跑成功/每日一次不再重跑/全部完成/无对应任务/检查出错/开关关闭/检查中停止/`_on_check_finished` post 取消分支、全局设置开关）；`verify_dc_v190_queue_window.py`（手动队列端到端）与 `verify_dc_v190_queue_cli.py`（CLI 顺序）关闭 `auto_rerun` 以保持单轮语义并适配 `fake_check` 新参数；全套回归通过。

## v1.10.26 补记：仅当日日志检查 + 周期日志队列判定 + 结束日常检查 + 定时强制暂停

- **核心检查（core.py）**：`METHODS` 精简为 `keyword`（当日日志命中关键字）/ `log_today`（当日有新日志）/ `file_exists`（指定文件当日修改过）三种，`METHOD_KEYS` 兼容旧 `keyword_today` / `file_today`；新增 `canonical_method(s)` 归一；`describe_rule` / `describe_failure` 文案全部改为当日口径；`Game.match_ts` 记录命中文件修改时间。`Engine._day_start`、`_files_with_mtime`（按 mtime 倒序，只保留 `>= window_start`）、`_search_files_detail` / `_match_method_detail`（返回 `(ok, n, err, match_ts)`，log_today 不再要求关键字）、`_scan_game_window`、`scan_cycle(game_name, since_ts, now)`（按刷新时间窗口检查单款游戏，不改页面/历史），`scan_item` 统一走当日窗口并支持 `Engine.since_overrides`；`match_game_name(cfg, names)` 把任务名/关联程序名/程序库名映射到检查清单游戏名。`pages.py` 规则编辑弹窗初始化把旧方式 key 归一到新方式。v1.10.26 不再删除任何游戏日志；部署配置脚本链 01 的「清空日志」步骤已移除、`清空自动化日志.py` 已移入回收站。
- **队列引擎（queue_engine.py）**：
  - `DEFAULT_SETTINGS` 新增 `final_check=True`、`force_pause_rules=[]`、`force_pause_delay_sec=30`；`PAUSE_ACTIONS` 五种动作（stop/exit/reboot/shutdown/sleep）、`PAUSE_RULES_MAX=30`；`sanitize_queue` 清洗规则（时间/动作合法、去重、延迟钳 5–600）。
  - `cycle_key(now, hhmm)` 按最近刷新点生成周期键；`due_pause_rules(settings, now, fired)` / `pause_fire_key(now, rule)` 定时规则匹配与当天一次记账。`queue_state` 每项新增 `auto_rerun_cycle`（`_sanitize_state` / `item_state` 读写，同时保留旧 `auto_rerun_date`）。
  - `check_queue_cycles(cfg, now, engine)`：按任务刷新时间扫描各任务当日周期日志，返回 `{item_id: {source: log|state, match_ts, rp, game, detail}}`，同游戏同刷新点缓存复用；对应不到日志项目的任务 `source="state"` 由队列记录兜底。
  - `build_execution_plan(..., cycle_meta=None, manual=False)`：`cycle_meta` 非空时启用新口径——日志 `match_ts >= rp` 已完成跳过（手动也跳过）；未完成时，本轮未执行过直接执行；已执行过且非手动跳过（等待重跑）；`manual=True` 强制未完成项全部重跑一次；`force_ids` 强制加入并标 `auto_rerun=True`；`source="state"` 沿用 `judge_executable` 并在手动时允许重跑已失败项。`cycle_meta=None` 保持旧语义兼容既有测试。`describe_item_status` 按手动执行口径给出卡片状态与原因。`refresh_wait_candidates(..., cycle_meta)` 周期模式只在已完成或已执行过时等待当天后续刷新点。`auto_rerun_item_ids_cycle(cfg, entries, cycle_meta)` 按周期日志结果找出本轮已执行仍未完成的任务（无日志项目的失败/超时视为未完成）。
- **主窗口（app.py）**：启动字段新增 `_queue_post_mode`（rerun/final）、`_queue_cycle_meta_cache` 与定时强制暂停状态（`_force_pause_pending/_force_pause_fired/_force_pause_day/_force_pause_timer` 1 秒）。`start_queue` 先 `_refresh_queue_cycle_meta` 再 `build_execution_plan(cycle_meta=..., manual=(trigger=="manual"))`，无任务时按周期 `refresh_wait_candidates`；全部已完成且无等待点直接提示不启动（非 CLI）。等待恢复 / 等待中编辑 / 运行中热加入 / 配置变更 / CLI `--run-queue` 均传 `cycle_meta`（热加入用缓存，其余按需刷新）。`_on_queue_cfg_changed` 在等待/运行中先刷新周期日志再重估。`_queue_after_round` 顺序：强制暂停待处理 → 自动重跑检查（`auto_rerun` 且有已执行项，`_queue_post_mode="rerun"`）→ 结束前日常检查（`final_check`，`_queue_post_mode="final"`）→ 收尾。`_queue_post_check_done` 的 rerun 模式用最新周期日志 + `auto_rerun_item_ids_cycle` 找候选，按 `auto_rerun_cycle != 当前周期键` 过滤（每任务每周期最多 1 次自动重跑），强制计划 `manual=False`、落盘 `auto_rerun_cycle/auto_rerun_date` 后开始下一轮；final 模式只记录结果并收尾。`_finalize_queue_session` 统一置 `_queue_running=False`、停热重估定时器、复位 post 状态，若有强制暂停待处理则交由 `_force_pause_after_stop` 而非自动退出/CLI。定时强制暂停：`_on_force_pause_tick`（每秒，先清跨天触发记录，仅队列运行/等待/检查时生效）→ `_trigger_force_pause`（置 pending；等待态 `_end_queue_wait`；检查态清状态；运行态 `cancel.set()` 强杀脚本/游戏，`_queue_after_round` 检测 pending 后走收尾）→ `_force_pause_after_stop`（stop：仅提示；exit：通知排空后退出；reboot/shutdown/sleep：弹出 `PowerActionDialog` 倒计时，取消保持停止，确认/超时调用 `_execute_power_action`）。`_shutdown` 停强制暂停定时器并清 pending。`page_queue.cycle_meta_provider` 注入 `_queue_cycle_meta_for_ui`。
- **界面（queue_page.py / relay_dialog.py）**：`QueuePage` 支持 `cycle_meta_provider`，卡片/摘要/预览按周期日志显示；`_PlanPreviewDialog` 支持 `cycle_meta`（手动口径）。`GlobalSettingsDialog` 新增 `sw_final_check`、暂停规则摘要 + 「编辑…」按钮，内容放进滚动区（最大 520px 高）适配小屏；`ForcePauseSettingsDialog` 支持多时间点 + 动作增删与校验（非法时间/动作拒绝、重复去重）；`PowerActionDialog` 倒计时窗（30 秒默认，可取消/立即执行，归零自动确认，显示动作名与进度条）。
- **文档与部署**：update.md / README.md / PROJECT.md 同步 v1.10.26，`core.APP_VERSION="1.10.26"`。部署配置备份后移除脚本链 01 的「清空日志」步骤（`清空自动化日志.py` 移入回收站）；打包 onedir 覆盖部署并启动。
- **验证**：`_test/verify_dc_v19126.py` 50 项全过；适配 `verify_dc_v190_queue_window.py` / `verify_dc_v190_queue_cli.py`（关闭 `final_check` 保持单轮语义）；既有 27 套回归全部通过。

## v1.10.27 补记：任务逻辑核查与描述文本同步

- **任务→检查项目匹配兜底**：core.match_game_name(cfg, names, paths=None) 保留同名（精确 / 忽略大小写）优先；名字都匹配不上时用新增的 core.match_game_by_path(cfg, paths) 按程序路径反查——①路径落在某款游戏程序目录之下取最长匹配，②否则从程序目录向上 1~2 层文件夹名套文件夹关键词映射（容器目录如 My-maawork 用 _has_hit_subdir() 跳过，避免误挂「明日方舟」）。queue_engine.check_queue_cycles() 传入任务路径与程序库路径，任务改过名 / 程序库条目名与游戏不同名时也能走周期日志判定，不再直接退回 state 兜底。
- **周期日志缓存过期**：MainWindow._queue_cycle_meta_cached(now, max_age=60.0) 记录 _queue_cycle_meta_ts（_refresh_queue_cycle_meta() 每次刷新时写入），超过 60 秒（或从未刷新）自动重扫；运行中 30 秒热加入定时器跨刷新点后不再一直拿启动时的旧周期元信息（启动 / 等待到点 / 配置变更处原本就强制刷新，保持不变）。
- **描述文本统一**：队列引擎 / 主窗口 / 队列页里 当日日志已完成 / 未完成 统一改为 本周期日志已完成 / 未完成（刷新点 04:00 时凌晨属于昨天 04:00 开始的周期，写「当日」不准确）；不可执行原因 本周期已执行过（当日日志未完成，等待重跑） 改为 本周期已执行过（本周期日志未完成，可手动重跑）；全局设置里「结束后自动检查日志：未完成的任务自动重跑（每项每天 1 次）」改为「每项每周期 1 次」并补充启动前周期日志判定与手动执行口径说明；任务编辑对话框「刷新时间」加悬停说明（决定周期归属、日志判定与自动重跑计数）；预览执行弹窗补充「按手动口径生成、本周期日志已完成跳过」说明；README / PROJECT / update.md 同步。
- **缓存/测试残留清理**：删除此前验证脚本遗留在 %TEMP% 的 dc_* 临时目录与 dc24*_*.png 截图，以及部署 config/ 下误生成的嵌套测试数据目录 config/config/（与同批测试遗留的 config/DailyCheck.txt、config/error_detect_state.json）和源码目录 __pycache__、工作区临时探针脚本。
- **热加入收尾竞态**：QueueRunner.add_entries() 的结束/取消判定与入队改在 _inbox_lock 内完成；主循环空档判定在锁内确认 _inbox 为空才置 _finished = True 并跳出，否则继续收一轮（v1.10.27，消除任务被吞掉的窄窗口）。
- **验证**：新增 _test/verify_dc_v19127.py 32 项全过（路径兜底匹配 / 容器跳过 / 周期日志判定与手动-自动口径 / 缓存 TTL / 文案断言）；既有回归全套通过。

## v1.10.28 补记：模拟器后台就绪 / 结束判定按 MuMu 多开设备判定

- **问题**：模拟器游戏的「游戏进程」是 MuMu 多开共用的 MuMuNxDevice.exe 等进程名。_fg_gate_open() 原来只做 _any_process_running(names)——只要另一台多开设备已经开着（或上一台还没关），新起的后台任务立刻被判定「已全部拉起」提前放行前台配对；game_closed / game_or_script_closed 口径下的在跑判定也会把别的多开设备当成自己的（自己的设备已停仍显示在跑，反之自己的游戏没起来却标记 game_seen）。
- **修复（queue_engine.py）**：新增 _emu_target_of_entry()（仅当游戏进程是模拟器且能从 M9A 实例配置严格读到 (MuMuManager.exe, 多开号) 时返回目标，不猜默认设备）与 _emu_device_flags()（返回 (是否在跑, 是否已就绪启动安卓)；缺字段/查询失败 -> (None, None)；_MUMU_STATE_TTL=2.0 秒节流，不每 tick 起子进程）。_arm_gate_ready() 记录 _gate_emu_target/_gate_emu_next/_gate_emu_flags，_fg_gate_open() 有目标设备时按该设备 is_android_started 放行，状态读不到回退 _any_process_running(names)，到 g_ready_timeout_sec 仍不就绪仍放行并写日志；_start() 的 slot 带出 emu_target/emu_next/emu_running，新增 _slot_game_running(slot, now) 供 _track_games(now) 与 _judge_finish(slot, rc, elapsed, now) 共用（game_seen / 游戏退出判定按目标设备状态；查询失败回退进程名）。PC 游戏与读不到目标配置的模拟器任务行为不变。
- **文档**：README / update.md / PROJECT.md 同步；core.APP_VERSION="1.10.28"。
- **验证**：新增 _test/verify_dc_v19128.py 26 项全过（模拟器/PC 目标定位、flags 组合、多开同名进程不提前放行、节流缓存、状态读不到回退、超时放行、_track_games/_judge_finish 按设备判定、_start/_arm_gate_ready 带出 emu_target）。

## v1.10.29 补记：连续 5 轮队列任务逻辑核查修复

- **第 1 轮（计划 / 数值清洗 / 时间）**：`_to_number()` 原来只拦 NaN、不拦 ±Infinity：Python `json.load` 默认接受 `Infinity` 字面量，`int(inf)` 抛 `OverflowError` 未被捕获，一份手改坏的配置（`max_retries: Infinity` 等）就能把 `sanitize_queue` / 配置加载打崩。改为 `math.isfinite()` + catch `OverflowError`；`sanitize_queue` 补齐上限钳制：`max_retries` 0~10、`bg_delay_sec` 0~60、`default_timeout_min` 1~1440、条目 `timeout_min` 0~1440（与界面步进器一致）；`latest_refresh_point()` 的「昨天」改为 `mktime(..., mday-1, ...)` 归一化（不再 `-86400`，夏令时地区不再差 1 小时）；`default_queue_cfg()` 深拷贝 `DEFAULT_SETTINGS`（原先浅拷贝共享 `force_pause_rules` 列表）；`sanitize_queue` 对非字符串 `program` 字段也标记 changed。
- **第 2 轮（app 会话语义 / 提示）**：`stop_queue()` 在结束后日志检查 / 自动重跑判定阶段取消时，补齐 `page_queue.set_status(...)`（区分 rerun「用户取消日志检查 / 自动重跑」与 final「用户取消结束前日常检查」），不再残留「正在检查…」文案；`start_queue()` 无可执行任务时的提示不再一律说「本周期日志均已完成」——若存在被停用 / 程序库缺失 / 路径为空等跳过项，改为「没有可执行任务（N 项已跳过，详见队列页原因）」；`_queue_after_round()` 的 `final_check` 仅在 `entries` 非空时触发（CLI `--run-queue` 无可执行任务时不再白跑一轮全量检查）。
- **第 3 轮（调度 / 运行中热加入取消）**：v1.10.24 起运行中可编辑队列，但删除 / 停用 / 改标签后的待执行任务仍在 pending 里会被照常执行。`QueueRunner` 新增线程安全 `skip_pending({item_id: 原因})` + `_skip_inbox`，`_drain_inbox()` 同一拍把仍在 pending 的条目移出、标 `status="skipped"`、`detail="未执行：<原因>"`（已运行 / 已完成的不动）；主窗口新增 `_queue_skip_invalid_pending()`（`_on_queue_cfg_changed` 运行态先调用）：已删除 / 已停用 / 标签筛选不再满足 / 程序库条目缺失 / 无路径的已知待执行项投递取消。
- **第 4 轮（统计 / 自动重跑口径）**：`skipped` 不进入 `failed/timeout` 统计（`_finish` 仍可置 done）、`_queue_after_round` 的已执行筛选与 `auto_rerun_item_ids_cycle` 都要求 done/failed/timeout 且 detail 不以「未执行」开头，被跳过项不会触发自动重跑；`_on_queue_done()` 对「全部 skipped」给出「队列结束：N 项已跳过，没有执行」而不是「0 项全部成功」。
- **第 5 轮（定时强制暂停规则）**：`due_pause_rules()` 同一分钟本来就只触发第一条，但配置清洗按 `(time, action)` 去重、弹窗也允许同一时间点加多个动作（后加的永不生效）。改为清洗按时间点去重（保留第一条）、`ForcePauseSettingsDialog.accept()` 对同一时间点不同动作直接报错「同一时间点只能设置一个动作」。
- **验证**：新增 `_test/verify_dc_v19129.py` 38 项全过；既有队列 / 调度 / 热加入 / 模拟器设备感知等回归全套通过。

## v1.10.30 补记：扩展启动参数（旧参数行为不变）

- **信息 / 维护类（不启动 GUI、不走单实例）**：`--version`；`--paths`（打印 config_dir / config_path / cache_dir / data_root / queue_state / queue_log_dir / automation_state / automation_log_dir / check_history，可 `--json`）；`--list-games` / `--list-rules` / `--list-queue` / `--list-tags` / `--list-chains` / `--list-programs` / `--list-history`（`_cli_list_data()` 生成结构化数据，`--json` 输出 JSON；`--list-queue` 用 `check_queue_cycles` + `describe_item_status` 给出每项可执行状态与原因）；`--queue-status`（读 `queue_state.json` 打印上次执行与各项状态）；`--run-program <名称>`（`automation.launch_program` 单独启动程序库条目）；`--autostart on|off`（`autostart.set_enabled` + `background.run_at_startup` 落盘）。输出统一走 `_cli_out()`（打包窗口程序无 stdout 时尝试 AttachConsole 写父控制台）。
- **队列 CLI 扩展**：`--item <任务名或ID>` 可多次传入（`queue_engine.resolve_item_refs()` 解析 id / 名称忽略大小写，未知任务报错退出码 2；`build_execution_plan(..., only_ids=...)` 只纳入指定任务且不消耗其它任务状态）；`--queue-manual` 让 `--run-queue` 走手动口径（`manual=True`）；两者与 `--tag` AND 兼容；`_queue_only_ids` 会随热加入 / 结束检查 / 自动重跑保留，热加入与自动重跑计划都带 `only_ids`；`--stop-queue` / `--stop-chain` 转发给已运行实例调用 `stop_queue()` / `stop_automation()`（无实例时退出码 1、不启动新窗口）。
- **脚本链 / 通知 / 窗口**：`--chain-resume`（断点续跑）、`--chain-from <N>`（1 基，转为 `start_index`，优先于 resume）在首次启动 `_boot_run_chain()` 与转发 `dispatch_payload()` 均透传；`--send-notify`（有 `last_result` 直接发送且不弹预览——临时置 `DC_NO_PREVIEW=1` 并恢复；无结果先静默检查一轮，`_on_check_finished` 里 `_cli_notify_after_check` 钩子补发，取消/出错不挂起；转发时登记 waiter/quit_after）；`--page <页面>`（中英文别名 → `show_main(page)`，转发 payload 带 `page`）。
- **兼容性**：旧参数 `--check / --notify / --run-queue / --tag / --run-chain / --quit-after / --hidden(--tray/--silent/--background/-t) / --show / --help(-h)` 解析与语义不变（`parse_cli` 仅新增字段与校验）；旧版无 `page` 字段的 payload 兼容。
- **文档与版本**：README 命令行参数表 / update.md / PROJECT.md 同步；`core.APP_VERSION="1.10.30"`。
- **验证**：新增 `_test/verify_dc_v19130.py` 71 项全过（旧参数回归 / 新参数解析与校验 / `resolve_item_refs` / `only_ids` 计划 / 信息命令 / `--run-program` 未知条目 / `--autostart` 落盘 / dispatch 各新分支 / `_boot_run_chain` 透传 / `--send-notify` 接线）；既有 CLI 回归通过。

## v1.10.31 补记：通知设置重构与五处设置 UI 合并

- **额外通知三档（core.py）**：`AUTO_NOTIFY_MODES = daily_first / always / off`、`AUTO_NOTIFY_MODE_KEYS`、`auto_notify_mode(cfg)`（兼容旧 `background.auto_notify` 布尔）、`set_auto_notify_mode(cfg, mode)`（同步旧布尔）、`plan_notify(..., auto_mode=None)`（off 不发 / always 忽略今日已推 / daily_first 今日未推才发；cancelled 与无渠道优先；cli_mode 不受三档限制）；`NOTIFY_CHANNEL_CHOICES = dingtalk / windows / both / none`、`notify_channel_choice(chans)`、`channels_of_choice(choice)`；`notify_separate(cfg)` / `set_notify_separate(cfg, on)` / `migrate_notify_v11031(cfg)`（旧配置显式独立 Webhook 视作已分离，自动补齐 `background.auto_notify_mode` 与 `notify.separate`）。`load_config()` 与 `MainWindow.__init__` 均执行迁移。
- **自动化独立通知（automation.py）**：`notify_cfg` 补 `step_enabled`、`summary_enabled` 与 `channels` 默认值；新增 `notify_channels(cfg, nf=None)`（统一模式 → `core.get_notify_channels`；分别模式 → `automation.notify.channels`）、`notify_dingtalk_creds(cfg, nf=None)`（统一模式始终取日常 `dingtalk` 凭据，分别模式取 `automation.notify` 凭据）、`migrate_notify_v11031(cfg)`（同步 `channels` 与 `windows_toast`）。
- **队列结束通知（queue_engine.py / app.py）**：`DEFAULT_SETTINGS["final_check_notify"] = False`，`sanitize_queue` 归一化；`_maybe_queue_final_notify(status)` 在 `_finalize_queue_session` 调用，仅当非 stopped、非强制暂停、未发过、末次日常检查成功、`final_check_notify` 开启且 `core.plan_notify` 放行时发一次日常检查通知（渠道/凭据/档位遵循「设置 → 通知」）；`_queue_post_check_ok` 由 `_queue_post_check_done` 按结果有效性统一置位（启动异常 / 取消 / fatal 不触发）；钉钉 worker 在途时不抢发、不误标已发；`_after_auto_notify_drain` 同时等待 `AutoNotifySender.pending()` 与 `notify_worker.isRunning()`；`_auto_notify_ding` 先校验 `"dingtalk" in automation.notify_channels(...)`，避免仅系统通知时误发钉钉。
- **五处设置 UI**：`pages.py` 新增 `DingtalkCredsDialog` 并重写 `SettingsPage._build_dingtalk`（渠道下拉 / 额外通知分段 / 通知方式分段 / 凭据与测试合并）；`automation_page.py` 通知节段改为粒度分段 + 沿用/分别分段 + 渠道下拉 + 凭据弹窗，链设置延迟改下拉；`queue_page.py` 全局设置拆「常用 / 高级」分段页（同容器显隐切换，避免 `QScrollArea.setWidget` 替换析构控件），新增「结束后发送通知（日常检查）」，强制暂停倒计时改下拉。
- **验证**：新增 `_test/verify_dc_v19131.py` 90 项全过；全套既有回归通过。

## v1.10.32 补记：刷新时间校正 + CLI 等待刷新点统一 + --force-queue

- **刷新时间校正（部署配置）**：依据 `D:/Automate/OneDragon ScriptChainer\config\script_chain\01.yml`～`04.yml` 首次执行时段与联网核实官方日常/合约刷新时刻（多时点按最晚节点），逐项写入 20 项 `queue.items[].refresh_time`：00:00 坎公骑冠剑/饼干人王国/梦幻模拟战/剑与远征启程/潮汐守望者/铃兰之剑；02:00 卡厄思梦境；03:00 第七史诗；04:00 原神/星铁/绝区零/崩坏三/明日方舟/FGO；05:00 1999/钢岚/天地劫/雷索纳斯/龙息神迹；08:00 众神派对。`default_refresh_time` 仍为 04:00（新增任务兜底）。
- **CLI 等待刷新点统一（queue_engine.py / app.py）**：`refresh_wait_candidates` 新增 `only_ids`、`include_future_days`；`_begin_queue_wait` 新增 `only_ids`、`manual`、`force` 并保存 `_queue_wait_force`；`_queue_resume_from_wait` / `_queue_wait_replan` 继承 `_queue_only_ids` 与 `_queue_wait_manual`；`_begin_queue_round` 未显式传 `only_ids` 时继承 `_queue_only_ids`；`_advance_cli_sequence` run_queue 分支在 `entries=[]` 且存在等待项时进入 `_begin_queue_wait`（而非 `begin_run([])` 立即结束），保留后续 CLI 步骤与 `--quit-after`；等待态已有 `_on_force_pause_tick` → `_trigger_force_pause` → `_finalize_queue_session("stopped")` 链路，不会提前回执。
- **`--force-queue` 启动参数（app.py）**：`parse_cli` 新增 `force_queue`（仅可与 `--run-queue` 联用），payload 传递；CLI 强制等待模式传 `include_future_days=True` 与 `force=True`，允许跨日刷新点，实际生命周期上限为全局设置 `force_pause_rules`（07:20 reboot），不新增独立超时数值。计划任务建议 `--run-queue --force-queue --check --quit-after`。
- **验证**：新增 `_test/verify_dc_v19132.py` 覆盖刷新时间清单、01:00:30 周期边界、only_ids 过滤、CLI 空计划等待、强制暂停与退出保护、`--force-queue` 解析与跨日等待。

## v1.10.33 补记：异常提示范围（全部/仅当天）+ 独立异常标签 + 队列轮次间续等与晚刷新口径

- **异常提示范围（core.py / pages.py）**：`ERROR_ALERT_SCOPES = (("all","全部提示"),("today","仅当天产生的"))`、`DEFAULT_ERROR_ALERT_SCOPE = "today"`、`error_alert_scope(cfg)` / `set_error_alert_scope(cfg, scope)`，`check.error_alert_scope` 写入 `load_config` 默认值；`day_start_ts(now)`、`_created_ts(path)`（Windows 优先 `st_birthtime`，否则 `st_ctime` = 创建时间）、`path_created_since(path, since_ts)`（目录本身或目录内任一文件/子目录创建时间 >= 阈值，`_path_created_since` 兼容别名）。`Engine.scan_errors` 在 `today` 模式下按创建时间过滤命中的 `on_error`/`screencap` 目录，过滤后的结果统一驱动通知、徽章、无错天数清零与结束前检查。设置页「检查参数」新增「异常提示范围」分段控件（`err_scope_seg`），`_save_check` / `refresh_check` 读写。
- **独立异常标签（widgets.py / pages.py）**：`GameRow` 用 `error_box` + `error_badges`（按标签名各自一个 `Badge`）替代单个 `error_badge`，不再合并成「on_error、screencap」一个标签；总览摘要对每个 `error_flags` 分别 `add_badge`。
- **队列轮次间续等刷新点（app.py / queue_engine.py）**：`next_force_pause_ts(settings, now)` 求下一次定时强制暂停时间；`refresh_wait_candidates` 过滤 `next_ts >= 下一次强制暂停` 的等待项（`--force-queue` 同样遵守）；新增 `_queue_continue_or_finalize(status)`：一轮结束且结束前检查/自动重跑完成后，仍有早于强制暂停的刷新点则进入等待（`_queue_wait_after_status` 记录原轮次状态），否则收尾；`_end_queue_wait` 支持 `finalize_status`，继续等待态被用户停止/无可等待任务时按原状态或 stopped 正常收尾；`_begin_queue_round` / `_begin_queue_wait` 重置继续等待标记。晚于/等于强制暂停的刷新点不等待，按「前一天周期」由下一轮队列以未完成日志纳入执行（如 07:20 强制暂停下的 08:00 众神派对在次日 01:00 执行）。
- **验证**：新增 `_test/verify_dc_v19133.py`（44 项）覆盖范围过滤/创建时间/独立标签/边界等待/轮次间续等/前一日周期口径；`verify_dc_v19131.py` 的 FakeWin 补绑定 `_queue_continue_or_finalize`；全套 33 套回归通过。

## v1.10.34 补记：修复双开（两个 MuMu 模拟器后台）冷启动时第二条启动指令被吞

- **现象 / 根因**：两个 MuMu 模拟器后台任务（如 龙息神迹 + 众神派对）同时被队列拉起时，两个 MFAAvalonia 会同时调用 MuMuManager 启动各自多开设备；实测其中一个的 `MuMuManager.exe version` 卡死不返回（PID 挂在 MFAADragonheir 下），对应 MAA 线程停在设备发现，设备 0 一直没有启动、任务一直「运行中」直到超时。另外 v1.10.28 起队列运行期为判模拟器设备状态，每 2 秒轮询一次 `MuMuManager.exe info --vmindex N`，在模拟器冷启动窗口与 MFAAvalonia 自己的 MuMuManager 调用形成并发冲突，加剧卡死风险。
- **修复（queue_engine.py）**：
  - 新增 `_emu_port_open(index, timeout=0.25)`：按 MuMu 多开 adb 端口 `16384 + 32 × index` 做 TCP 探测；`_emu_device_flags(target)` 与 `_slot_game_running()` 改用该探测，不再周期性启动 `MuMuManager info` 子进程（`_emu_target_of_entry` 仍只读 M9A 配置 JSON 定位多开号）。
  - `QueueRunner._emu_startup_busy(now)`：若存在正在冷启动的模拟器后台（`kind=bg`、有 `emu_target`、设备端口未开、启动未满 `EMU_START_WAIT_MAX=120` 秒），`_fill` 第 3 步（无前台时后台按设备并发）先不启动下一个模拟器后台，等前一个设备端口就绪后再起；超时 120 秒仍未就绪则放行避免死等。PC 游戏后台、已有就绪设备的并发不受影响。
  - 仍保留 v1.10.28 的「不同多开设备不共享 MuMuNxDevice.exe 进程名」语义（现在由端口区分）；前台门控 `_fg_gate_open` 同步改用端口就绪判定。
- **验证**：新增 `_test/verify_dc_v19134.py` 17 项全过（本地监听端口验证 `_emu_port_open`；`_emu_device_flags` 走端口且不调 `automation.mumu_device_state`；`_slot_game_running` 不调 MuMuManager；`_emu_startup_busy`/`_fill` 冷启动串行：首个未就绪不启第二个、就绪后放行、超过等待上限放行）；更新 `verify_dc_v19128.py` 适配端口探测；既有队列 / 调度 / 设置回归通过。
- **文档与版本**：README / PROJECT / update.md 同步；`core.APP_VERSION="1.10.34"`。

## v1.10.35 补记：队列执行窗 / 程序库 UI 优化与信息共享

- **队列执行窗（queue_window.py）**：默认 860×560（最小 660×430）、根间距 10/8/10/10+6、待执行与已完成列表高度 118→92、槽位卡内边距收紧、日志标题缩短（完整说明进 tooltip）。待执行行的「N 秒后重跑」倒计时由 `_tick_pending()` 逐秒刷新、到点自动重建；任务状态翻转仍由 entry 事件即时重建（当前任务一结束，下一项立刻进槽位/待执行刷新）。
- **会话收尾（app.py）**：`_finalize_queue_session()` 在会话真正结束（非用户停止 / 非强制暂停 / 非 CLI 序列）后 1.5 秒自动关闭执行窗口；最终汇总通知在最后一轮 `_on_queue_done` 发出（本轮有条目才发，CLI 无可执行任务不再发空汇总）；每轮结束同步 `page_programs.refresh_program_records()`。
- **程序库（programs_page.py / automation_page.py）**：`_merged_runs()` 合并脚本链（auto-日期.log 解析）与队列运行记录（`queue_engine.last_queue_run_records()`，program 关联名优先、同名取较新）；`showEvent` 切页即时刷新；`ProgramRow.set_records()` meta 行改短词（最近检查 未完成 / 最近运行 完成…，timeout→失败、skipped→已跳过），完整说明（含来源「队列/脚本链」与尝试次数）进悬停提示——修复「日常未完成」等长文案在省略标签里被裁成「常未完成」的遮掩问题。
- **验证**：新增 `_test/verify_dc_v19135.py` 22 项全过；既有回归通过。
- **文档与版本**：README / PROJECT / update.md 同步；`core.APP_VERSION="1.10.35"`。

## v1.10.36 补记：界面层次感优化 + 队列任务「单独运行」按钮

- **队列执行页（queue_page.py）**：工具栏放入圆角面板卡片（`_bar_card`），列表上方增加「任务列表」区块标题（强调色竖条 + 副提示）；任务卡左侧按运行类别画色条（前台=强调蓝 / 后台=成功绿 / 单独运行=橙），名称字号 13 加粗；每张任务卡新增「▶ 单独运行」图标按钮（`QueueItemCard.run_requested` → `QueuePage._run_single()`）：解析程序库引用 / 任务路径并直调 `automation.launch_program()`，不经过队列调度与日志判定，py 类型映射 python；程序库缺失 / 无路径给出提示；通过 `QueuePage.toast_msg`（app 接线到全局 toast）与状态行反馈，并写一条队列日志。空任务列表改为带标题的空态卡片。
- **队列执行窗（queue_window.py）**：顶栏强调色竖条 + 15px 标题 + 状态胶囊 + 分隔线；运行槽位卡 `SlotCard.paintEvent` 改用强调色边框 + 左侧强调色条（视觉主体）；待执行 / 已完成列表与调度日志分别装入圆角分区面板（`pend_panel` / `done_panel` / `log_panel`），日志面板凹陷区分；主题切换经 `_style_hierarchy()` 同步刷新分区样式；显隐逻辑保持旧接口兼容（`pending_lbl` / `_pend_scroll` / `done_scroll`）。
- **程序库（programs_page.py / automation_page.py）**：列表上方新增「程序列表」区块标题（强调条 + 来源提示：最近检查来自日常记录 · 最近运行合并脚本链与队列执行）；`ProgramRow` 左侧按类型画色条（程序=强调蓝 / 脚本=橙 / 批处理=绿）。
- **验证**：新增 `_test/verify_dc_v19136.py` 18 项全过（单独运行按钮/信号/launch 调用与异常提示/py 映射；执行窗分区与显隐；程序库层次与绘制）；既有队列页 / 执行窗回归通过。
- **文档与版本**：README / PROJECT / update.md 同步；`core.APP_VERSION="1.10.36"`。

## v1.10.37 补记：终末地（MaaEnd / MXU）完成判定修正

- **规则修正（core.py）**：`DAILY_GAMES` 中终末地 `target` 与 `BUILTIN_RULES` 的 `r_endfield` 关键词由 `MXU_KILLPROC` 改为 `Tasker.Task.Succeeded] [details={"entry":"DailyRewardStart"`；原因：`MXU_KILLPROC` 只是 MXU 启动时注册自定义动作 `MXU_KILLPROC_ACTION` 的名字（`maafw.log` / `mxu-tauri.log` 每次启动必打印），用作关键词会让任意一次启动都被判为「日常已完成」；改为 MaaFW 事件行「日常奖励 DailyRewards 子任务成功」（entry=DailyRewardStart）。
- **部署配置**：终末地移出 `check.removed_games`，`automation.programs` 与 `queue.items` 各新增终末地条目（`D:\Automate\MaaEnd\MaaEnd.exe`，`--autostart -i "快速日常" --quit-after-run`，`tag_foreground`、刷新 04:00、`game_process=Endfield.exe`）；同日恢复被旧实例回写的坎公骑冠剑 3 处 `-i "日常任务"`、Maa_bbb 2 处 `--force-restart`、链步骤名 4 处补右括号。
- **验证**：今日 13:08–13:28「快速日常」有 DailyRewards / ProtocolSpace 失败，新规则下 `--check` 判终末地「未完成」（20 成功 / 1 失败）；旧规则曾误判「已完成」。
- **文档与版本**：README / PROJECT / update.md 同步；`core.APP_VERSION="1.10.37"`。
