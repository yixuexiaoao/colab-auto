# 更新日志 (Changelog)

本文件记录 `colab-auto` 的版本迭代说明、核心功能变更与稳定性修复。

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
