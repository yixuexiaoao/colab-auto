# 更新日志 (Changelog)

本文件记录 `colab-auto` 的版本迭代说明、核心功能变更与稳定性修复。

## [v2.1.1] - 2026-12-15

### 新增
- **`colab exec` 执行前运行时代理秒级预检与「忙时自动中断」**：
  - `colab_notebook_runner` 新增 `_precheck_kernel_before_exec`（`run_notebook_on_session` 新增 `interrupt_if_busy` 与 `proxy_probe_fn` 参数），在触发 `colab exec` 前通过代理快检内核状态：遇到 `BUSY`（未开启自动中断时）、`NOT_FOUND` 或 `AUTH_ERROR` 立即拦截返回，避免无效排队等待超时。
  - 笔记调试控制台工具栏新增 **「忙时自动中断」** 勾选框（`auto_interrupt_busy_var`），开启后遇到 `BUSY` 会自动调用 `ops.interrupt_session_kernel` 发送远端 SIGINT 并轮询恢复空闲后继续执行；若仍繁忙或未启用自动中断，单元卡片与顶部状态胶囊同步显示专属 `⚠️ 内核正忙` 状态反馈与操作指引。

### 优化
- **全局过滤 `google-colab-cli` 版本更新横幅**：
  - `colab_gpu_grabber` 新增 `is_colab_update_banner_line` 与 `strip_colab_update_banner`，精准剥离 4 类 CLI 更新提醒行及关联空行，并应用至 `_summarize_output`、`fetch_usage_info`、GUI `usage_result` 状态条、`colab_notebook_runner` 流式输出/历史恢复及 `colab_auto_ops` 状态与纯文本日志导出（保留 JSON/JSONL 结构），防止「查配额」摘要与错误/超时尾行被更新横幅挤占。
- **超时复核、通用笔记状态同步与文档同步**：
  - `_exec_colab_subcommand` 发生 `TimeoutExpired` 时先过滤更新横幅再提取最后 3 行线索，并经代理复核远端是否仍处于 `BUSY` 状态给出针对性提示；通用非 Strata 笔记开启「📊 实时性能监控面板」采集成功时同步更新主界面 `_session_nb_states` 状态条；同步更新 `README.md` 至 v2.1.1 实际界面与参数。

### 修复
- **修复空闲态停止卡死在「⏹ 正在停止...」**：调试控制台空闲态点击「⏹ 停止当前执行」并完成远端中断请求后，投递 `debug_win_interrupt_done` 事件恢复顶部状态胶囊（`🟢 已发中断，核对中...` 并触发远端核对，或失败时显示 `⚠️ 中断未成功`），不再永久卡在红色停止状态。
- **修复回放历史日志误覆写实时状态**：`_append_debug_window_line(..., replay=True)` 在打开调试窗或探活恢复历史记录时仅插入文本与高亮 URL 标签，不再覆写 `running`、`post_grab_auto`、`status_lbl` 或 `public_url_var`。
- **修复指定单元范围预勾与自动运行中并发同步**：`_populate_left_panel()` 根据 `auto_run_cell_scope="selected"` 与 `auto_run_cells` 正确初始化单元勾选状态；`auto_running=True` 打开调试窗时立即禁用非监控单元「▶ 运行」按钮防止误并发点击。

### 验证
- 全量 8 个 Python 模块 `py_compile`、`node --check colab_autorun.user.js`、`--doctor` 环境自检（`7 正常，0 警告，0 错误`）、GUI 阻断弹窗扫描（`messagebox.showerror=0`，`messagebox.showwarning=0`）、`verify_colab_auto.py`（4/4 组全部通过）与 `verify_console_upgrade.py`（6/6 组全部通过，含新增 `v2.1.1` 更新横幅清洗、`BUSY`/`NOT_FOUND`/`AUTH_ERROR` 预检与自动中断、空闲停止恢复、历史回放隔离及指定单元初始同步测试）全部通过。

---

## [v2.1.0] - 2026-12-15

### 新增
- **独立笔记控制台多单元单独启停与可折叠参数卡片**：
  - 调试控制台默认尺寸升级为 `1180x740`（`minsize(920, 560)`），左栏新增 **「全选」「仅核心」「展开参数」「折叠参数」** 快捷条，为每个代码单元渲染独立卡片、状态徽章（`⚪ 空闲` / `⚡ 运行中` / `✅ 完成` / `❌ 失败` / `⏹ 已停` / `📊 监控看板` / `📊 监控中`）、独立操作按钮（`▶ 运行` / `⏹ 停止` / `▶ 启动监控` / `⏹ 停止监控`）及参数折叠切换（核心单元或参数 `<= 3` 项默认展开，其余多参可选单元默认折叠）；单单元执行期间自动禁用其余普通单元按钮防止并发冲突。
  - `NotebookCellPlan` 新增 `is_monitor_cell` 字段与 `_is_monitor_dashboard_cell` 识别逻辑，自动识别含持续循环与实时刷新（如 `while True` 配合 `display(HTML` / `clear_output`）的监控看板单元；`run_notebook_on_session`（本地 `.ipynb` / 远端 VM / GitHub / Gist 分支）与 `_build_remote_notebook_exec_code` 全面支持 `selected_cells`（与 1-based 代码单元编号严格对齐），并自动跳过死循环监控单元以免阻塞内核。
- **原生「📊 实时性能监控面板」与双通道指标采集**：
  - 调试控制台右栏升级为双标签页（**「📟 实时内核输出」** + **「📊 实时性能监控面板」**），提供与左栏监控卡片双向同步的启停控制、「🔄 立即刷新」、刷新间隔选择（`2s` / `3s` / `5s` / `10s` / `15s`，自动同步单元参数 `REFRESH_INTERVAL_SEC`）、高对比度服务状态卡片、2×2 核心 KPI 网格（解码速率与 Prompt 耗时、累计 Token 与请求数、投机解码命中率与对话缓存、GPU 利用率/温度/功耗）、Canvas 显存/RAM 动态进度条及最近 40 次采样 3 线趋势图（支持 `<Configure>` 自适应重绘）。
  - 新增 `collect_session_performance_metrics` 与 `_build_remote_perf_metrics_code`：优先通过 SSH 并发采集 Strata/vLLM 指标与 GPU/Host 硬件遥测（内核 `BUSY` 时仍可采集，兼容无 `psutil` 环境回退 `/proc/meminfo` 与 `/proc/stat`/`/proc/loadavg`）；回退路径先经运行时代理探活，确认 `BUSY` 时直接跳过 `colab exec`（返回 `busy_skipped=True` 与 `channel="proxy_busy"`）并保留看板已有有效读数，遇 `NOT_FOUND` / `AUTH_ERROR` 自动停止监控轮询；捕获的公网隧道地址仅同步顶栏快捷栏与状态缓存，不写入主日志。
- **远端内核中断信号（SIGINT）**：
  - `colab_auto_ops` 新增 `interrupt_session_kernel`，基于本地代理配置直连或通过 `/api/kernels` 优先发现 `busy`/`starting` 内核发送 `POST /api/kernels/{id}/interrupt`（遇到 `404` 自动重发现并重试一次，`401/403` 与异常文本均执行代理 Token 脱敏）；调试窗「⏹ 停止当前执行」与单单元「⏹ 停止」同步置位本地停止事件并发送远端 SIGINT，而不释放 GPU 会话。
- **抢卡后自动运行单元范围配置与只读查看区分**：
  - `colab_auto_config`、`colab_auto_config.example.json` 与 `colab_gpu_grabber` 新增 `auto_run_cell_scope`（`all` / `selected`）、`auto_run_cells`、`parse_auto_run_cells_spec`（支持英文/中文逗号及 `N`/`START-END` 范围校验与去重升序）、`--auto-run-cells` CLI 参数及 `_run_auto_run_notebook_step` `selected_cells` 透传；主界面「② 目标笔记本与自动运行」新增范围下拉框、输入框联动状态与非阻断 **「选择...」** 单元勾选弹窗（`_choose_auto_run_cells_dialog`）。
  - 右侧「连接与运行」将「▶ 运行笔记」改为 **「查看笔记运行情况」**（`view_selected_notebook_status_action`），参数弹窗底部按钮改为 **「保存并打开控制台」**，手动选中已有会话执行网页打开或复制链接时不再附带 `#colab_auto_run=1`，防止误在已运行会话上重复触发全本自动运行。

### 优化
- 将「复制直连链接」按钮文案微调为「复制链接」，保证主界面紧凑布局（`winfo_reqwidth() <= 940`）；调试窗口关闭及主界面 `shutdown()` 统一取消监控定时器并清理线程状态。

### 修复
- 修复调试窗口 `debug_win_done` 事件处理未同步判定 `stop_evt.is_set()` 导致远端中断返回非标准停止文本时顶部状态胶囊被覆写为「❌ 执行失败」的问题，确保与单元卡片一致显示「⏹ 已手动停止」。

### 验证
- 全部 8 个 Python 模块 `py_compile`、`node --check colab_autorun.user.js`、`--doctor` 环境自检（`7 正常，0 警告，0 错误`）、GUI 零错误/警告弹窗扫描（`0`）、`v2.0.2` 回归套件（`verify_colab_auto.py` 4 项）与新增综合回归套件（`verify_console_upgrade.py` 5 组，覆盖远端中断与 Token 脱敏、监控单元识别与本地/远端/GitHub 过滤、多通道性能采集、`parse_auto_run_cells_spec` 与透传，以及亮/暗双主题离屏 Tkinter 控制台全链路测试）全部通过。

---

## [v2.0.2] - 2026-12-15

### 修复
- **目标笔记本「清空」未删除历史记录与未持久化**：修复 `clear_notebook_url` 仅清空内存变量、既不清理 `saved_notebooks` 下拉历史也不写入 `colab_auto_config.json` 的缺陷；点击 **「清空」** 现同步清空当前输入框、下拉历史记录并立即原子持久化到配置文件（不受表单其他未填完字段阻断），重启软件后不再恢复旧链接。
- **「加入常用」校验与持久化**：`add_current_notebook` 改用严格 HTTP(S) URL 校验（拦截缺失域名或含空格的非法地址），去重并立即同步写入配置文件，避免未手动点击「保存配置」重启后丢失。
- **「参数...」弹窗与独立调试控制台修复**：
  - 移除 `_open_notebook_params_dialog` 中的阻断式 `messagebox.showinfo` 弹窗，统一改为纯日志提示并尊重无弹窗模式；修复 `BooleanVar`/`StringVar` 未绑定 `master=dlg`、深色主题下画布白底、跳过单元（如步骤 2/3）参数不可见等问题。
  - 修复两处弹窗使用 `bind_all`/`unbind_all("<MouseWheel>")` 误破坏主界面滚轮绑定、未兼容高精度触控板小 `delta` 与内容不足一页滚出空白的问题，改为窗口局部作用域滚轮监听。
  - 修复独立调试控制台点击「↻ 重载笔记参数」后标题栏/顶部笔记文件名未刷新、空路径提示文字误写按钮名称，以及点击「🌐 打开笔记手动运行」时未剥离 `#colab_auto_run=1` 导致误触发油猴自动运行的问题。
- **未绑定会话 `--authuser` 账号索引丢失**：为 `build_connect_url` 增加 `authuser` 参数并在 `resolve_connect_url` 与 GUI `_resolve_session_url` 中透传，避免未绑定会话打开或复制直连链接时丢失多账号索引。
- **自动运行超时校验与状态条同步**：拦截非法 `auto_run_timeout` 输入（防止静默退化为无限超时）；关闭独立调试窗口或使用双重模式手动运行笔记时同步记录会话状态与公网 API 缓存，实时刷新状态徽章与「📋 复制 API」按钮；在 `colab_notebook_runner` 中收紧 `@param` 原始/布尔类型正则匹配并支持 `None` 原样写回。

### 新增
- **单条历史删除与路径一键清空**：在「② 目标笔记本与自动运行」新增 **「删此条」** 按钮（仅从常用历史移除当前链接并持久化）及本地/云端笔记路径 **「清空」** 按钮；配置归一化自动剥离 Windows「复制文件地址」自带的外层引号，并在开启自动运行但路径与 URL 均为空时于启动抢卡前输出日志提醒。

### 验证
- 全部 8 个 Python 模块 `py_compile`、`node --check colab_autorun.user.js`、零错误/警告阻断弹窗扫描、离屏 Tk 布局宽度检查（`winfo_reqwidth() <= 940`）以及涵盖清空/重启持久化、单条删除、深色参数弹窗、原始参数写回、`authuser` 透传、超时校验与状态条同步的真实 Tkinter 回归测试全部通过。

---

## [v2.0.1] - 2026-12-14

### 修复
- **公网 API 复制/访问防日志外泄**：主界面选中栏「📋 复制 API」以及双栏调试控制台「📋 复制公网 API」「🌐 访问检测」操作保留完整剪贴板内容与浏览器跳转能力，但不再将明文临时公网隧道地址（如 `trycloudflare.com` / `ngrok` / `gradio.live`）写入主日志或调试日志，避免外发排错日志时误泄露服务入口。

### 优化
- **运行日志默认脱敏导出**：在 `export_logs_dialog`（「导出日志...」）新增 `_sanitize_exported_log_text` 自动脱敏管线，导出文件默认对临时公网隧道 URL、Google Drive 笔记本 ID、常见 Webhook Token、查询参数/Bearer 令牌及本机用户目录路径进行 `<REDACTED_TUNNEL>` / `<REDACTED_DRIVE_ID>` / `<REDACTED>` / `<USER>` 脱敏处理，同时保留GUI 界面实时查看的完整性。

### 验证
- 全量 8 个 Python 模块 `py_compile`、`node --check colab_autorun.user.js`、`--doctor` 环境自检（`7 正常，0 警告，0 错误`）、零弹窗校验（`0`）与全部 **145 项离线单元测试**通过（新增脱敏专项回归测试）。

---

## [v2.0.0] - 2026-12-14

### 新增
- **内核状态条与双栏调试控制台**：
  - 在 GUI 右侧「活跃会话」选中栏内嵌实时笔记状态徽章与快捷按钮（`📋 笔记控制台`、`🔄 查状态`、`📋 复制 API`），支持随时探测内核状态、刷新远端服务状态并一键复制自动捕获的公网 API 地址（支持 `trycloudflare.com` / `ngrok` / `gradio.live` 常见隧道 URL）。
  - 新增双栏「笔记状态与调试控制台」（`open_kernel_debug_window`）：左侧支持按单元勾选要执行的 `.ipynb` 代码块并可视化编辑 `# @param` 表单参数；右侧实时流式展示内核输出日志，支持 `▶ 直接运行笔记`、`🌐 打开笔记手动运行`、`🔄 刷新远端状态`、`⏹ 停止执行`、`💾 仅保存参数` 与 `↻ 重载笔记参数`。
  - 在「抢卡与目标 -> 目标笔记本与自动运行」新增 **「抢卡成功/内核执行时弹出独立调试展示窗口（推荐）」** 开关及 **「参数...」** 独立参数编辑对话框（`_open_notebook_params_dialog`）。
- **`.ipynb` 表单参数解析与保真写回**：
  - 支持 `{type: "raw"}` / `number` / `integer` / `slider` 数值与布尔/字符串字面量的无损类型写回，避免误加引号破坏笔记本参数格式；采用原子写文件保护本地 `.ipynb` 不受损毁。
- **自动运行与容错恢复增强**：
  - 新增 **无输出空闲超时**（`idle_timeout`，存在实时进度输出时自动续期，`0` 表示不限）与 `\r` 进度条节流显示。
  - 支持公开 GitHub / Gist 链接直跑、`# colab-auto: skip` / `skip-autorun` 单元跳过、`--auto-run-continue-on-error` 单单元报错续跑，以及 `/content/drive/` 10 秒挂载刷盘等待；私有 Google Drive 路径留空时，抢卡（开启打开浏览器）与手动点击「▶ 运行笔记」自动附加 `#colab_auto_run=1` 交由油猴脚本接力。
  - 新增 **断连自动重抢**（`--auto-regrab`）：保活确认会话已释放（`NOT_FOUND`）时自动触发新一轮抢卡；状态栏新增当前会话已运行时长与参考 CU 消耗估算。
- **工作区与开发联动**：
  - 新增非模态远程文件管理器（`/content` 目录浏览、上传、下载与二次确认删除）、VS Code Remote-SSH 配置生成与端口转发（`--export-ssh-config` / `--ssh-forward-ports`、`~/.ssh/config` 定界块原子更新）及 `colab exec` 执行历史导出（`.ipynb` / `.md` / `.txt` / `.jsonl`）。
- **浏览器油猴脚本升级（`colab_autorun.user.js` v1.3.0）**：
  - 增加 `isNotebookAlreadyRunning()` 防重复运行校验、「不受信任笔记本 / Run anyway / 仍然运行」自动确认弹窗（严格跳过 CAPTCHA 与无 GPU 提示）、12 秒触发核验与单次升级回退、右下角状态浮层以及 `55~70s` 温和保活心跳。

### 优化
- **运维探活快路径与自适应冷却**：
  - `probe_session_health` 在本地 `sessions.json` Token 距过期 ≥ 6 分钟时优先直连运行时代理 `/api/kernels` 与 `/api/sessions`，跳过 `colab status` 子进程冷启动。
  - `query_gpu_telemetry` 连续多次 SSH 失败后自动进入 180 秒冷却窗口并优先复用前置代理状态探测，避免 `IDLE` 会话反复等待 20 秒 SSH 超时。
- **风控识别、超时对账与绑定去重**：
  - `classify_assign_error` 拆分强认证错误（`invalid_grant` / `401` / `ADC` 等）与泛化 `HTTP 403`，当响应体包含 `usage limit`、`captcha`、`abuse` 等信号时优先判定为 `rate_limit`。
  - `TIMEOUT_ERROR_PATTERNS` 增补 `connecttimeout`、`timeouterror`、`504`、`gateway timeout`，触发超时后云端会话核对；`allocate_bound_session` 通过 `_format_request_error_body` 脱敏附加错误摘要，并在写入 `sessions.json` 前按 `endpoint` 复用既有会话名防止重复条目。
- **并发通知、界面交互与代码去重**：
  - `notify_success` 同步完成复制与开窗后，通过线程池并发派发桌面通知、提示音、TTS 语音、Webhook 与通知命令。
  - GUI 输入预览与估算启用 80ms 防抖，全局错误/警告全部统一改为纯日志输出（0 阻断弹窗），解除关闭态下拉框滚轮误改，右栏紧凑布局适配 `940x650` 默认窗口。
  - `build_colab_autorun_userscript` 改为直接读取同目录 [`colab_autorun.user.js`](colab_autorun.user.js)，消除重复脚本维护；提取共享原子写函数 `_write_text_atomic`。

### 修复
- 修复 `run_subprocess_managed` 开启实时流回调时传递 `newline` 导致 Python `Popen` 抛出 `TypeError` 的问题，改为二进制管道 + `io.TextIOWrapper(..., newline="")` 包装，并补充 `pending_cr_line` 尾行刷新与 `\r\n`→`\n` 归一化。
- 修复 `_rebuild_log_view` 潜在 `NameError`、调试窗/参数弹窗销毁钩子句柄泄漏、`debug_win_log` 重复写入与主日志过滤模式下漏镜像的问题；将笔记日志从逐行同步落盘改为内存聚合 + 1 秒防抖写盘及 5,000 行裁剪上限，并支持关闭窗口或主退出时统一终止关联运行任务。
- 修复 `probe_session_notebook_state` 使用正确 `status_ok` 字段并在 `NOT_FOUND` / `AUTH_ERROR` / 中断时跳过冗余日志导出；修复 `run_idle_guard_loop` 在终态会话失效或认证过期时未自动退出循环的问题。
- 修复 `colab_gpu_grabber._redact_webhook_url` 处理异常端口与方括号 IPv6 主机的边界缺陷；通过 `.gitignore` 排除运行时状态文件 `session_notebook_states.json` 并完善 `colab_auto_config.example.json` 脱敏默认模板。

### 验证
- 全量 8 个 Python 模块 `py_compile` 字节码检查通过、`node --check colab_autorun.user.js` 语法检查通过、`--doctor` 环境自检通过（7 正常 / 0 警告 / 0 错误）、GUI 阻断弹窗扫描为 `0`、全量 144 项离线/模拟单元测试与离屏 Tk 布局测试（`winfo_reqwidth() <= 940`）全部通过。
- **注**：真实 Google Colab 云端 GPU 分配、在线 OAuth 运行时及实网 SSH/Kernel 联调未在本次离线测试环境中执行。

---

## [v1.0.0] - 初始版本

### 新增
- 支持多 GPU/TPU 优先级抢卡（`L4`、`A100`、`G4`、`T4`、`H100`、`V5E1`、`V6E1`）、运行窗口调度、已有会话复用与可重试错误核对。
- 实现与 Colab 网页端一致的 `nbh` 原生笔记本会话绑定与 `/api/sessions` 预注册，解决浏览器打开显示「未知笔记本 / 代码执行程序已断开连接」问题。
- 提供 Tkinter 桌面控制台、CLI 参数入口、防风控 `GrabPacer`、保活心跳、GPU 遥测防空烧、真关机核验、403 WebSocket SSH 补丁与多渠道通知。
