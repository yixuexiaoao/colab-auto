# colab-auto

基于 [`googlecolab/google-colab-cli`](https://github.com/googlecolab/google-colab-cli) 构建的 **Google Colab GPU/TPU 定时抢卡、原生笔记本会话绑定、自动运行与运维控制台**，同时提供高 DPI 桌面图形界面（Tkinter GUI）与自动化命令行脚本（CLI）。

> [!NOTE]
> 本项目仓库默认已通过 [`.gitignore`](.gitignore) 屏蔽本地 `.venv/`、个人配置（`colab_auto_config.json`）、命名配置目录（`profiles/`）与本地绑定状态（`session_bindings.json`），不会上传任何个人账号凭据、Webhook 密钥或私人笔记链接。

---

## 核心功能一览

- **多型号优先级抢卡与时段调度**：支持 `L4`、`A100`、`G4`、`T4`、`H100`（GPU）及 `V5E1`、`V6E1`（TPU）自定义优先级排序，支持高内存规格（`--high-mem`）、运行时间窗口（UTC+8）、已占型号跳过 / 已有会话复用、可重试错误云端核对与无卡 CPU 保底申请。
- **原生笔记本会话绑定（打开即接入）**：根据 Google Drive / Colab / GitHub / Gist / `empty.ipynb` 链接计算前端一致的 `nbh` 哈希并在运行时 proxy 预注册 `/api/sessions`，解决打开浏览器后显示「未知笔记本 / 代码执行程序已断开连接」且无法切换到已抢机器的问题。
- **防风控节流守护 (`GrabPacer`)**：内置三档节奏预设（`稳健防风控(推荐)` / `均衡模式` / `标准快速`），提供型号间随机抖动、429/CAPTCHA/412 错误分类、单型号冷却、自适应指数退避与滚动 1 小时请求上限控制。
- **抢卡后自动运行笔记（双方案互补）**：
  - **`kernel` 模式（免插件）**：通过 `colab exec` 内核通道运行 VM 路径（`/content/...`、`/drive/...`）、本地 `.ipynb`/`.py` 或公开 GitHub 笔记本；针对开启了浏览器打开的私有 Google Drive 链接，会自动附加 `#colab_auto_run=1` 交由油猴脚本处理。
  - **`browser_script` 模式（网页 UI 全部运行）**：搭配仓库内置的 [`colab_autorun.user.js`](colab_autorun.user.js)（v1.2.0），支持穿透 Shadow DOM 等待连接就绪并触发 `Ctrl+F9 / Cmd+F9` 全部运行，同时内置温和的浏览器端防断连保活（遇到 CAPTCHA 会自动暂停交由人工处理）。
  - **`both` 模式**：先内核执行并同步附带网页自动运行锚点。
- **非侵入式运维监控与真关机**：
  - **运行时代理保活心跳 (`probe_channel="proxy"`)**：优先读取运行时代理 `/api/kernels` 与 `/api/sessions`（支持 `sessions.json` 并发读重试、XSSI 剥离与超时重试），在笔记执行（`BUSY`）期间**不向内核注入代码**；且跨线程 `colab ssh` 由互斥锁串行保护，并在 `colab exec` 超时后自动二次核查代理 `BUSY` 状态，大幅减少超时误报。
  - **算力防空烧监护 (`IdleGuardEvaluator`)**：按显卡型号功耗阈值与 GPU 利用率判定连续空载时长，触发预警与可选云端二次核验真关机（支持 `[?]` 孤儿会话解绑）。
  - **纯日志排错与防误触界面**：全部报错与预警统一带「解决办法：」写入日志面板而不弹模态阻塞窗；关闭态下拉框/数值框已解除滚轮误改绑定（防止滚动设置页时意外将认证模式从 `oauth2` 误触成 `adc`）。
- **多渠道通知与抢卡后初始化流水线**：支持自动打开浏览器、复制链接、Windows Toast、三档提示音、系统语音播报（TTS）、Webhook（飞书 / 钉钉 / 企业微信 / Discord / ntfy / Bark / Telegram / 通用 JSON）、自定义命令行脚本，以及抢卡后自动挂载 Drive、安装依赖包、执行初始化脚本。

---

## 快速上手与操作指引

### 1. 环境准备

- **操作系统**：Windows 10 / 11（GUI / `.cmd` 一键脚本主要面向 Windows 优化；纯 Python 核心脚本亦可跨平台运行）
- **Python 与包管理器**：Python `3.12+` 与 [`uv`](https://docs.astral.sh/uv/)（若尚未安装 `uv`，可在 PowerShell 执行 `irm https://astral.sh/uv/install.ps1 | iex` 或参考官方文档安装）
- **可选组件**：
  - **浏览器油猴扩展**（Tampermonkey 或 Violentmonkey）：仅使用 `browser_script` 网页自动点击「全部运行」时需要
  - **OpenSSH 客户端**（Windows 可选功能 / Git for Windows）：仅使用内置「SSH 终端」弹窗连入远程 Shell 时需要；常规健康探针、GPU 遥测与保活支持通过运行时代理与内核通道免 SSH 运行

### 2. 获取代码与首次授权登录

在 `colab-auto` 目录下执行：

```powershell
git clone https://github.com/yixuexiaoao/colab-auto.git
cd colab-auto

# 首次初始化本地 .venv 并完成 Google OAuth 登录（按终端提示在浏览器完成授权）
.\colab.cmd sessions
```

> [!TIP]
> 如需从零模板开始自定义参数，可复制 [`colab_auto_config.example.json`](colab_auto_config.example.json) 为 `colab_auto_config.json`，或在启动图形界面后直接点击 **「保存配置」** 自动生成。

### 3. 启动图形界面（推荐）

- **无黑窗启动（推荐）**：双击 [`gui.cmd`](gui.cmd)，或执行：
  ```powershell
  .\gui.cmd
  ```
- **控制台调试模式**（保留终端窗口便于查看底层日志）：
  ```powershell
  .\gui.cmd --console
  ```
- **通过 CLI 入口启动**：
  ```powershell
  .\start.cmd --gui
  ```

### 4. 图形界面四步配置与日常使用流程

启动后窗口分为 **左侧四大配置页签** 与 **右侧活跃会话及运行日志面板**：

1. **页签 ①「抢卡与目标」**：
   - 在 **① 加速器勾选与优先级排序** 中勾选所需 GPU/TPU（如 `L4`、`A100`、`G4`、`T4`、`H100`、`V5E1`、`V6E1`）并调整先后顺序。
   - 在 **② 目标笔记本与自动运行** 中填入你的目标笔记本直连 URL，保持勾选 **「抢卡时绑定目标笔记本会话（推荐）」**。若需打开后自动运行：
     - 私有 Google Drive 笔记本且已开启浏览器打开：建议运行方式选择 **「浏览器油猴脚本」**，并在浏览器安装导入 [`colab_autorun.user.js`](colab_autorun.user.js)（面板提供一键复制/导出）；即使保持「内核直接执行」且路径留空，打开浏览器时也会自动附加 `#colab_auto_run=1`。
     - 本地 `.ipynb`/`.py` 或公开 GitHub 链接 / VM 内 `/content/drive/...` 路径：选择 **「内核直接执行」** 即可免插件执行。
   - 在 **③ 防风控节流与时段轮询** 中选择节奏预设（建议 **「稳健防风控(推荐)」**）与运行时间窗口（UTC+8）。
2. **页签 ②「通知与自动化」**：
   - 勾选抢到后的动作（自动打开浏览器、桌面通知、提示音、语音播报），按需开启 Webhook（支持飞书、钉钉、企业微信、Discord、ntfy、Bark、Telegram）并可点击 **「测试通知」** 验通。
   - 按需开启抢卡后自动化流水线（挂载 Drive、自动 `pip install`、执行初始化脚本/笔记本）。
3. **页签 ③「守护与高级」**：
   - 按需开启 **「抢卡成功后自动开启保活心跳」**、**「抢卡成功后自动开启防空烧监护」**（实机抢卡后会自动错峰 3 秒 / 12 秒启动，防止并发冲撞）、释放后云端核验真关机与 `[?]` 孤儿会话解绑。
   - **重要认证提示**：个人 Google 账号使用 **`默认(空)`** 或 **`oauth2`** 即可，**切勿选择 `adc`**（仅限已配置 `gcloud auth application-default login` 的云环境）。界面已禁用关闭态下拉框滚轮切换以防止误改。
4. **页签 ④「配置方案与界面」**：
   - 可将当前整套设置 **「另存为新名称...」** 到 `profiles/`（支持多个账号/机型独立方案切换），也可切换浅色/深色主题、窗口置顶及日志字号。
5. **右侧「活跃会话与控制」面板**：
   - 顶部工具栏：**`刷新`**、**`查配额`**、**`新建 CPU`**、**`OAuth 登录`**、**`SSH 密钥`**（一键生成与现有 `id_rsa` 共存的 Ed25519 公钥）。
   - 会话列表与单会话操作：刷新或抢卡成功后仅 1 个会话时会自动选中（多人多卡亦可手动点选，刷新列表保留选中行）；下方可一键执行 **`浏览器打开`**、**`运行笔记`**、**`复制直连链接`**、**`SSH 终端`**（自动应用 403 WebSocket 补丁）、**`释放会话`**、**`健康探针`**、**`GPU 遥测`**、**`保活心跳`**、**`防空烧`**、**`重启内核`**。
   - 底部日志区支持按 **`全部 / 仅告警与错误 / 仅成功`** 过滤与导出日志文件。

---

## 核心模块与技术机制详解

### 打开后自动运行笔记（内核执行与浏览器油猴脚本双方案）

> 为什么 Colab URL 没有原生自动运行参数？Google Colab 网页端出于安全限制，不接受类似 `?autorun=1` 的参数在打开页面后自动运行代码。因此 `colab-auto` 提供了「内核直接执行」与「浏览器油猴脚本」两套方案。

1. **内核直接执行（`kernel` 模式，免插件）**
   - 抢卡或点击右侧 **「运行笔记」** 时，由 [`colab_notebook_runner.py`](colab_notebook_runner.py) 通过 `colab exec` Jupyter 内核通道直接运行代码/单元格：
     - **VM 路径**：`/content/xxx.ipynb`、`/content/xxx.py`、`/drive/MyDrive/xxx.ipynb` 直接在云端环境执行（执行 `.ipynb` 单元时使用 `store_history=False`）。
     - **本地 `.ipynb` / `.py` 文件**：通过 `TemporaryDirectory` 复制临时副本执行并在结束后自动清理，不污染源文件。
     - **公开 GitHub 链接**：支持 `github.com/.../blob/...` 自动转换为 `raw.githubusercontent.com` 获取并执行。
     - **私有 Google Drive 笔记说明**：因 `google-colab-cli` 默认 OAuth 作用域受限为 `drive.file`，内核通道无法匿名或直接下载他人/私人 Google Drive 笔记本。当配置为 `kernel`、路径为空、目标为 Drive 链接且启用了 `open_browser` 时，抢卡循环会自动附加 `#colab_auto_run=1` 并给出单条提示，由浏览器油猴脚本接管自动运行。
2. **浏览器油猴脚本（`browser_script` 模式，网页 UI 全部运行 + 网页端防断连）**
   - 打开浏览器时在 URL 末尾追加 `#colab_auto_run=1` 锚点（[`colab_session_binder.py`](colab_session_binder.py) 会自动清理该锚点，不影响 `nbh` 绑定哈希计算）。
   - 将 [`colab_autorun.user.js`](colab_autorun.user.js) 导入 Tampermonkey / Violentmonkey 后，脚本在 `document-start` 捕获并移除 hash 标记（防止手动刷新重复执行），穿透 Shadow DOM 等待最多 `60` 秒至编辑器与运行时就绪后触发一次全部运行，并开启 `55~70s` 抖动防断连活动；若检测到 CAPTCHA / 人机验证会自动暂停所有动作并提示人工处理。
3. **双重模式（`both`）**
   - 先通过内核执行指定笔记，同时在浏览器链接末尾附带 `#colab_auto_run=1`。

### 抢卡效率、防风控与运行期可靠性保护

- **分层防风控节流 ([`colab_grab_guard.py`](colab_grab_guard.py))**：
  - 支持型号间随机抖动（`[0.6x, 1.4x] * inter_gpu_delay_sec`）与轮询随机抖动（`[0, poll_jitter_sec]`）。
  - 错误分级处理（`classify_assign_error`）：`auth` / `rate_limit` / `notebook_conflict` 立即中止本轮避免硬撞；`too_many_sessions` (412) 与 `not_entitled` 触发单型号冷却；常规 `capacity` 无卡整轮失败才叠加自适应指数退避。
  - 支持滚动 1 小时最大尝试次数控制（`max_attempts_per_hour`）。
- **保活心跳、防空烧与 SSH 并发保护 ([`colab_auto_ops.py`](colab_auto_ops.py))**：
  - 读取 `sessions.json` 支持 3 次短重试以规避 `colab-cli` 写入窗口导致的 Windows 瞬态读冲突；运行时代理 `/api/kernels` 探测默认 12 秒超时（探针最高 15 秒 / 遥测预检最高 12 秒）、支持 XSSI `)]}'` 前缀剥离与 1 次瞬态超时/5xx/429 重试。
  - 模块级 `_SSH_OPS_LOCK` 串行化跨线程 `colab ssh` 调用，避免保活与防空烧并发碰撞触发 `/colab/ssh` 并发限制（退出码 255）。
  - 当 `colab ssh` 或 `colab exec` 因用户笔记单元刚刚开始执行（`IDLE -> BUSY`）而触发 20 秒超时，会自动通过运行时代理复核一次状态；若确认内核处于 `BUSY`，自动视为活跃执行而非超时报错。
- **HTTP 403 WebSocket `Origin` 补丁 ([`colab_ssh_helper.py`](colab_ssh_helper.py))**：
  - 针对 `google-colab-cli 0.8.0` 建立 `/colab/ssh` WebSocket 隧道默认未传 `suppress_origin=True` 导致 403 握手失败的问题，`--patched-ssh` 仅在内存中对 `websocket.WebSocket.connect` 与 `colab_cli.commands.ssh._proxy_command` 进行幂等包装，绝不修改 `.venv` 第三方包源码。
- **长时驻留资源与内存防护 ([`colab_auto_gui.py`](colab_auto_gui.py))**：
  - 所有只读文本框设置 `undo=False`、`O(1)` 行计数裁剪、`20000` 条日志镜像过滤、`4096` 上限有界事件队列分批消费、关键按钮单飞锁 `_inflight_tasks`、`run_subprocess_managed` 200KB 有界尾流与跨平台进程树终止，以及 `shutdown()` 全量定时器/追踪器/弹窗销毁。

---

## 常见报错与排查建议

| 常见现象 / 报错关键词 | 原因说明 | 排查与解决建议 |
|---|---|---|
| `Application Default Credentials` / `set-up-adc` / `default credentials were not found` | 认证模式 (`--auth`) 被设为 `adc`，但本机未配置 GCP Application Default Credentials | 个人账号请在 **「守护与高级 -> 认证模式 (`--auth`)」** 切回 **「默认(空)」** 或 **`oauth2`**，然后重新点击 **「刷新会话」** / **「查询配额」**；新版已禁用下拉框滚轮误改并会自动提示 |
| `Exit 255` / `no SSH public key found in ~/.ssh/` / `Permission denied (publickey)` | 本地 `~/.ssh` 缺少 `id_ed25519.pub` / `id_ecdsa.pub`，或系统未安装 OpenSSH 客户端 | 点击 GUI 工具栏 **「SSH 密钥」** 一键生成 Ed25519 公钥（或执行 `ssh-keygen -t ed25519`）；探针、GPU 遥测与保活已支持自动回退代理 / 内核通道 |
| 仅检测到 `id_rsa` / `unsupported key type (ssh-rsa)` | `google-colab-cli` 与 Colab 服务端不支持 RSA 密钥 | 点击 **「SSH 密钥」** 生成与旧 `id_rsa` 共存的 Ed25519 密钥（绝不覆盖已有文件） |
| `HTTP 403` / `/colab/ssh` 握手拒绝 / `ProxyCommand` 隧道失败 | 原生 `colab ssh` 缺少 `suppress_origin=True` 导致 WebSocket 403 | 优先使用 GUI **「SSH 终端」**（默认走 `--patched-ssh`）；若普通 API 返回 403 或凭据过期，请点击 **「OAuth 登录」** |
| OAuth 失效 / `invalid_grant` / `401 Unauthorized` / `EOFError` | 本地 OAuth Refresh Token 过期、被撤销或未完成登录 | 点击 GUI **「OAuth 登录」**（或运行 `.\colab.cmd sessions`）在浏览器重新授权 |
| 孤儿 `[?]` 会话无法探针 / SSH / 重启 / 保活 | 云端有残留运行时但本地 `sessions.json` 无对应会话名 | 点击 **「刷新」** 同步；`[?]` 会话支持勾选「允许直接解绑 `[?]` 孤儿会话」后直接 **「释放会话」** |
| `nvidia-smi` 不可用 / `NVIDIA-SMI not found` | 当前选中会话为 `CPU` / `CPU-HIGH` / `TPU (V5E1/V6E1)` | GPU 遥测与防空烧仅适用于 NVIDIA GPU 运行时，非 GPU 会话下防空烧会自动跳过 |
| 请求超时 / `HTTP 429` / `502` / `503` / 代理异常 | 本地代理不通、跨区代理握手抖动或 Colab 服务端限流 | 用 **「环境自检」** / `.\start.cmd --doctor` 核查代理环境变量；限流时请开启 **「稳健防风控(推荐)」** 降低请求频率，切勿高并发强刷 |
| `Usage Limit` / `CAPTCHA` / `HTTP 412` | 触发 Colab 动态配额风控、人机验证或并发会话数达上限 | 限流期间等待 `GrabPacer` 自动冷却退避；`412` 时先在右侧 **「释放会话」** 腾出名额 |
| 自动运行提示私有 Drive 笔记本 `drive.file` 权限受限 | CLI OAuth 仅授权读取本工具创建的文件，无法匿名下载私有 Drive 笔记 | 选择本地 `.ipynb`/`.py` 文件、填挂载后的 `/content/drive/...` 路径，或启用 **「浏览器油猴脚本」** 模式（开启「浏览器打开」时 `kernel` 模式也会自动附加 `#colab_auto_run=1` 接力） |

---

## 命令行 (CLI) 快速使用

在 `colab-auto` 目录下执行：

```powershell
# 1. 首次 OAuth 登录（仅需一次）
.\colab.cmd sessions

# 2. 被动环境自检与硬件规格速查（不触发 OAuth 或外网分配，敏感信息自动脱敏）
.\start.cmd --doctor
.\start.cmd --specs
.\start.cmd --doctor --json

# 3. 试运行检查当前时段与参数（不真正申请 GPU）
.\start.cmd --dry-run

# 4. 测试本地通知与系统语音播报
.\start.cmd --test-notify --voice-notify

# 5. 默认策略抢卡 / 指定笔记本与 Webhook 推送（示例均为占位符）
.\start.cmd
.\start.cmd --notebook-url "https://colab.research.google.com/drive/<YOUR_NOTEBOOK_ID>"
.\start.cmd --webhook "https://open.feishu.cn/open-apis/bot/v2/hook/<YOUR_WEBHOOK_TOKEN>"
.\start.cmd --gpus "L4,A100,G4" --windows "6-11,14-20" --interval 30 --high-mem

# 6. 加载命名配置方案（CLI 显式参数可临时覆盖方案字段）
.\start.cmd --list-profiles
.\start.cmd --profile A100夜间
.\start.cmd --profile A100夜间 --interval 15 --no-open-browser

# 7. 直接打开已有会话并接管指定笔记本
.\start.cmd --open-session
.\start.cmd --open-session A100

# 8. 申请 TPU（V5E1 / V6E1）与抢卡后流水线示例
.\start.cmd --gpus "V5E1,V6E1" --reuse-existing --reconcile-retryable --jitter 5 --allow-cpu-fallback
.\start.cmd --mount-drive --post-install "accelerate,bitsandbytes" --post-exec .\init.py --auto-run-notebook --auto-run-mode kernel --auto-run-file .\train.ipynb
```

完整 CLI 参数列表可通过 `.\start.cmd --help` 查看，常用扩展参数如下：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--gpus` | `L4,A100,G4` | 目标型号优先级列表（支持 `T4,L4,A100,G4,H100,V5E1,V6E1`） |
| `--windows` | `6-11,14-20` | 运行北京时间（UTC+8）窗口，如 `0-24` 为全天 |
| `--interval SEC` | `30` | 轮询间隔秒数 |
| `--jitter SEC` | `0` | 轮询间隔附加随机抖动上限秒数 `[0, jitter]` |
| `--high-mem` | 关闭 | 申请高内存实例 |
| `--reuse-existing` | 关闭 | 若服务端已有匹配优先级的活跃会话，直接复用并打开 |
| `--reconcile-retryable` / `--reconcile-delay SEC` | 关闭 / `3.0` | 遇到 `502`/`503` 等可重试错误后延迟核对云端是否已实际分配 |
| `--allow-cpu-fallback` | 关闭 | 本轮 GPU/TPU 均失败时尝试申请 CPU 保底 |
| `--target-count N` | `1` | 抢够指定卡数后退出 |
| `--notebook-url URL` / `--no-bind-notebook` | 无 / 开启绑定 | 目标笔记本直连地址与禁用原生 `nbh` 绑定开关 |
| `--authuser N` | 不指定 | Google 多账号浏览器索引（如 `0`、`1`） |
| `--auto-run-notebook` / `--auto-run-mode` / `--auto-run-file` | 关闭 / `kernel` / 空 | 抢卡后自动运行笔记（`kernel` / `browser_script` / `both`） |
| `--no-anti-flag` / `--inter-gpu-delay` / `--max-backoff` / `--gpu-cooldown` / `--max-attempts-per-hour` | 开启 / `2.5` / `300` / `300` / `60` | `GrabPacer` 防风控节流守护全套参数 |
| `--voice-notify` / `--voice-text TPL` / `--sound-mode` | 关闭 / 默认 / `chime` | 系统 TTS 语音播报与 `chime/beep/urgent` 提示音 |
| `--warn-high-burn-rate` / `--low-ccu-warn CU` | 关闭 / `10.0` | 高功耗费率提示与 Compute Units 余额预警阈值 |
| `--mount-drive` / `--post-install` / `--post-exec` | 关闭 | 抢卡后自动挂载 Drive、安装包、执行本地脚本/笔记 |
| `--webhook URL` / `--webhook-provider` / `--telegram-chat-id` | 无 / `auto` / 环境变量 | 远程消息推送配置 |
| `--profile NAME` / `--list-profiles` | 无 | 读取或列出 `profiles/` 下命名配置方案 |
| `--auth oauth2\|adc` / `--public-api` | 默认 | 传递 CLI 全局认证策略或环境自检模式 |
| `--doctor` / `--specs` / `--json` / `--gui` | 关闭 | 环境自检、硬件规格表、JSON 输出与图形界面入口 |

---

## 目录结构

```text
colab-auto/
├── colab_gpu_grabber.py          # 抢卡核心主脚本与 CLI 入口
├── colab_auto_gui.py             # 高 DPI Tkinter 四页签图形控制台
├── colab_auto_config.py          # 配置模型、策略预设、防风控预设与命名方案管理
├── colab_auto_ops.py             # 健康探针、Runtime Proxy 保活、GPU 遥测、防空烧、真关机与自检
├── colab_session_binder.py       # 原生笔记本 nbh 哈希绑定与 /api/sessions 预注册
├── colab_grab_guard.py           # 防风控节流 Pacer 与受控子进程管理
├── colab_notebook_runner.py      # 内核直跑与浏览器自动运行辅助
├── colab_ssh_helper.py           # SSH 诊断、Ed25519 生成、中文排障映射与 403 补丁包装
├── colab_autorun.user.js         # Tampermonkey/Violentmonkey 自动运行与防断连脚本 (v1.2.0)
├── colab_auto_config.example.json# 全脱敏默认配置模板（可复制为 colab_auto_config.json 使用）
├── gui.cmd / start.cmd / colab.cmd# Windows 启动与快捷 CLI 入口
├── pyproject.toml / uv.lock      # Python >= 3.12 与 google-colab-cli >= 0.8.0 依赖锁定
└── .gitignore                    # 排除 .venv/、colab_auto_config.json、session_bindings.json、profiles/
```

---

## 隐私与安全说明

- **本地配置隔离**：实际使用的 `colab_auto_config.json`（含个人 Drive 链接、Webhook 密钥）、`profiles/*.json`、`session_bindings.json` 与 `.venv/` 均已写入 `.gitignore`；本工具日志及 `--doctor` 诊断也会自动对代理凭据和运行时 Token 做 `<REDACTED>` 脱敏处理。
- **OAuth 凭据保管**：登录授权交由 `google-colab-cli` 保存在操作系统原生密钥库（Windows Credential Manager / Keyring）与本地 `~/.config/colab-cli/` 中，仓库本身不包含也不传输任何 OAuth Client Secret 或用户私钥。
- **使用提醒**：切勿将包含真实 Webhook Key、Telegram Bot Token 或私人云盘链接的配置文件提交到公开仓库。

---

## 致谢与开源说明（Acknowledgements）

感谢以下优秀的开源作者与项目为 `colab-auto` 提供了核心运行时基础与关键设计启发：

- **Google LLC / `googlecolab`** — [`googlecolab/google-colab-cli`](https://github.com/googlecolab/google-colab-cli)（Apache-2.0 License）
  感谢官方 CLI 提供的 Google Colab 授权认证、运行时分配、Jupyter WebSocket / Kernel 通信与会话状态管理底座。
- **`@CameronBadman`** — [`CameronBadman/better-google-colab-cli`](https://github.com/CameronBadman/better-google-colab-cli)（Apache-2.0 License）
  感谢在已有会话复用（`--reuse-existing`）、可重试错误云端核对、轮询抖动、CPU 保底申请、被动环境自检（`--doctor`）、硬件规格与余额预警（`--specs`）、命名配置方案、JSON 结构化输出以及抢卡后自动化流水线等方面的优秀设计与代码思路启发。
- **`@lgyStoic`** — [`lgyStoic/colab-ultra`](https://github.com/lgyStoic/colab-ultra)
  感谢在释放会话云端二次核验真关机、孤儿会话 `[?]` 解绑、健康探针、内核重启、SSH 终端联动、`nvidia-smi` GPU 实时遥测、算力防空烧定时守护以及系统 TTS 语音播报等方面的宝贵设计理念启发。
