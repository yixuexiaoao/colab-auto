# colab-auto

基于 [`googlecolab/google-colab-cli`](https://github.com/googlecolab/google-colab-cli) 构建的 **Google Colab GPU/TPU 定时抢卡、原生笔记本会话绑定、自动运行与运维控制台**，同时提供高 DPI 桌面图形界面（Tkinter GUI）与自动化命令行脚本（CLI）。

> [!NOTE]
> 本项目仓库默认已通过 [`.gitignore`](.gitignore) 屏蔽本地 `.venv/`、个人配置（`colab_auto_config.json`）、命名配置目录（`profiles/`）、本地绑定状态（`session_bindings.json`）与运行时笔记日志状态（`session_notebook_states.json`），不会上传任何个人账号凭据、Webhook 密钥或私人笔记链接。

---

## 核心功能一览

- **多型号优先级抢卡与时段调度**：支持 `L4`、`A100`、`G4`、`T4`、`H100`（GPU）及 `V5E1`、`V6E1`（TPU）自定义优先级排序，支持高内存规格（`--high-mem`）、运行时间窗口（UTC+8）、已占型号跳过 / 已有会话复用、可重试错误云端核对与无卡 CPU 保底申请。
- **原生笔记本会话绑定（打开即接入）**：根据 Google Drive / Colab / GitHub / Gist / `empty.ipynb` 链接计算前端一致的 `nbh` 哈希并在运行时 proxy 预注册 `/api/sessions`，解决打开浏览器后显示「未知笔记本 / 代码执行程序已断开连接」且无法切换到已抢机器的问题。
- **防风控节流守护 (`GrabPacer`)**：内置三档节奏预设（`稳健防风控(推荐)` / `均衡模式` / `标准快速`），提供型号间随机抖动、429/CAPTCHA/412 错误分类、单型号冷却、自适应指数退避与滚动 1 小时请求上限控制。
- **抢卡后自动运行笔记（双方案互补）**：
  - **`kernel` 模式（免插件）**：通过 `colab exec` 内核通道运行 VM 路径（`/content/...`、`/drive/...`）、本地 `.ipynb`/`.py`、公开 **GitHub** 仓库或 **GitHub Gist** 笔记本；支持单元跳过标记（`metadata.tags` 含 `skip-autorun` 或代码含 `# colab-auto: skip`，绝不修改本地源文件）、指定单元范围（`--auto-run-cells`）、**单单元报错继续执行 (`--auto-run-continue-on-error`)** 以及执行前 `BUSY`/`NOT_FOUND`/`AUTH_ERROR` 运行时代理秒级预检（可选「忙时自动中断」发送 SIGINT 恢复后继续执行），并针对 `/content/drive/` 提供 10 秒挂载刷盘等待及瞬态连接异常 1 次自动重试；针对私有 Google Drive 链接（路径留空时），仅在**抢卡成功自动运行**流程（开启打开浏览器）中自动附加 `#colab_auto_run=1` 交由浏览器油猴脚本接力；手动选中已有会话点击「查看笔记运行情况」「🌐 网页打开」或「复制链接」仅查看或接入运行环境，不会重复运行或附加 `#colab_auto_run=1`。
  - **`browser_script` 模式（网页 UI 全部运行）**：搭配仓库内置的 [`colab_autorun.user.js`](colab_autorun.user.js)（**v1.3.0**），支持 O(1) 短路穿透 Shadow DOM 等待就绪并触发 `Ctrl+F9 / Cmd+F9` 全部运行，内置 **防重复运行保护**、**自动确认「不受信任笔记本 / Run anyway / 仍然运行」弹窗**（严格跳过 CAPTCHA 与无 GPU 警告）、12 秒触发核验与单次自动升级回退、右下角非阻塞状态浮层以及温和浏览器端防断连保活。
  - **`both` 模式**：先内核执行并同步附带网页自动运行锚点。
- **非侵入式运维监控、开发工作区联动与真关机**：
  - **运行时代理快路径与自适应冷却 (`probe_channel="proxy"`)**：本地会话 Token 有效期充足（距过期 ≥ 6 分钟）时直接通过进程内代理 `/api/kernels` 探测，跳过 `colab status` 子进程冷启动；`query_gpu_telemetry` 连续多次 SSH 失败时进入 180 秒自适应冷却并优先由代理探测 `BUSY` 状态，大幅减少 20 秒超时等待；跨线程 `colab ssh` 仍由互斥锁串行保护。
  - **算力防空烧监护、CU 估算与断连自动重抢**：按显卡型号功耗阈值与 GPU 利用率判定空载时长，触发预警与可选云端二次核验真关机（支持 `[?]` 孤儿会话解绑）；状态栏实时显示当前会话**已运行时长与估算 CU 消耗**（如 `已运行 12m · 约 1.74 CU`）；开启 **断连自动重抢 (`--auto-regrab`)** 后，保活确认会话已释放（`NOT_FOUND`）时自动拉起新一轮抢卡。
  - **工作区文件传输、VS Code Remote-SSH 与历史导出**：GUI 右侧「工作区与开发」提供非模态**远程文件管理器**（浏览 `/content` 目录、上传、下载与二次确认删除）、**VS Code Remote-SSH 配置与端口转发**（自动生成带 403 WebSocket 补丁 `ProxyCommand` 与 `LocalForward` 的 `~/.ssh/config` 块并一键拉起 VS Code，CLI 亦提供 `--export-ssh-config` / `--ssh-forward-ports`），以及 **执行历史导出**（`.ipynb` / `.md` / `.txt` / `.jsonl`）。
  - **纯日志排错、防抖预览与防误触界面**：全部报错与预警统一带「解决办法：」写入日志面板而不弹错误/警告阻塞窗；表单输入对 CLI 预览与指标估算启用 **80ms 防抖**；关闭态下拉框/数值框已解除滚轮误改绑定。
- **并发多渠道通知与抢卡后初始化流水线**：先同步完成复制链接与打开浏览器，再并发派发 Windows Toast、三档提示音、系统语音播报（TTS）、Webhook（飞书 / 钉钉 / 企业微信 / Discord / ntfy / Bark / Telegram / 通用 JSON）与自定义命令行脚本，显著降低多渠道通知耗时；支持抢卡后自动挂载 Drive、安装依赖包、执行初始化脚本。

---

## 最新更新说明（v2.1.1）

详细版本记录请参阅 [`CHANGELOG.md`](CHANGELOG.md)，v2.0.2 ~ v2.1.1 核心增强与优化如下：

- **目标笔记本清空 / 删除单条与持久化**：Tab ①「清空」现同步清理当前 URL 与常用下拉历史并立即原子持久化；新增「删此条」仅移除单条常用记录，笔记路径亦支持一键「清空」；「加入常用」启用严格 HTTP(S) 校验并即时落盘。
- **抢卡自动运行单元范围（`--auto-run-cells`）与只读查看区分**：新增 `auto_run_cell_scope`（全部单元 / 仅运行指定单元）与非阻断「选择...」单元勾选弹窗；右栏「连接与运行」将原运行入口改为 **`查看笔记运行情况`**、「复制直连链接」改为 **`复制链接`**，明确区分「抢卡成功后自动运行笔记」与「手动选中已有会话仅查看/接入运行环境，不会重复运行或附加 `#colab_auto_run=1`」。
- **笔记控制台单单元独立启停、可折叠参数与 SIGINT 真中断**：调试控制台左栏为每个代码单元渲染独立卡片、状态徽章与 `▶ 运行` / `⏹ 停止`（或监控卡片 `▶ 启动监控` / `⏹ 停止监控`）按钮，单单元运行期间互斥禁用其余普通单元；支持 `interrupt_session_kernel` 向远端 `/api/kernels/{id}/interrupt` 发送 SIGINT 真中断而不释放 GPU 会话，并修复空闲态点击「⏹ 停止当前执行」卡在停止提示与历史回放覆写实时状态的问题。
- **原生「📊 实时性能监控面板」**：调试控制台右栏升级为「📟 实时内核输出」与「📊 实时性能监控面板」双标签页，通过优先 SSH（内核 `BUSY` 时亦可采集）与代理探活 + `colab exec` 双通道采集 KPI、显存/RAM 动态进度条与最近 40 次采样趋势图（普通非 Strata 笔记开启监控亦同步刷新主界面会话状态条），捕获的公网隧道地址仅更新顶栏与缓存而不写入主日志。
- **`BUSY` 秒级预检 / 「忙时自动中断」与 `colab-cli` 更新横幅过滤**：`colab exec` 执行前通过运行时代理快检 `BUSY`/`NOT_FOUND`/`AUTH_ERROR` 立即拦截；调试控制台新增 **「忙时自动中断」** 开关及 `⚠️ 内核正忙` 状态反馈；新增全局 `strip_colab_update_banner` / `is_colab_update_banner_line` 过滤 `google-colab-cli` 版本更新横幅，保障「查配额」摘要、报错/超时尾行及导出日志清晰完整。
- **既有基础能力（v2.0.0）**：双栏 `# @param` 参数编辑与无损写回（保留 `{type:"raw"}` 等字面量）、单元跳过、`--auto-run-continue-on-error`、Proxy 快路径与 SSH 冷却、零阻断弹窗日志排错、油猴脚本 v1.3.0 与自动脱敏导出。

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
   - 在 **② 目标笔记本与自动运行** 中填入你的目标笔记本直连 URL（支持 **「加入常用」「删此条」「清空」**，其中「清空」会同步清空当前地址与下拉历史并立即持久化），保持勾选 **「抢卡时绑定目标笔记本会话（推荐）」**。若需抢卡成功后自动运行：
     - 本地 `.ipynb`/`.py`、公开 GitHub / Gist 链接或 VM 内 `/content/drive/...` 路径：选择 **「内核直接执行」** 即可免插件执行；可在 **「自动运行单元」** 中选择「默认全部单元（跳过标记单元）」或「仅运行指定单元」，并通过输入框或 **「选择...」** 弹窗勾选指定编号（对应 CLI `--auto-run-cells`）；若使用本地 `.ipynb`，可点击路径右侧 **「参数...」** 可视化修改 `# @param` 表单参数（底部支持 **「保存并打开控制台」**），按需设置 **「无输出超时(秒)」**（有实时进度自动续期，`0` 表示不限）、勾选 **「单单元报错时继续运行后续单元」** 与 **「抢卡成功/内核执行时弹出独立调试展示窗口（推荐）」**，也可在代码单元添加 `# colab-auto: skip` / `skip-autorun` 标签跳过指定单元。
     - 私有 Google Drive 笔记本且路径留空：建议运行方式选择 **「浏览器油猴脚本」**，并在浏览器安装导入 [`colab_autorun.user.js`](colab_autorun.user.js) **v1.3.0**（面板提供一键复制/导出）；即使保持「内核直接执行」且路径留空，**抢卡成功自动运行**并打开浏览器时也会自动附加 `#colab_auto_run=1` 交由油猴脚本接力。而**手动选中已有会话**点击右侧「查看笔记运行情况」「🌐 网页打开」或「复制链接」时，仅用于查看或接入运行环境，不会重复触发全本运行或附加 `#colab_auto_run=1`。
   - 在 **③ 防风控节流与时段轮询** 中选择节奏预设（建议 **「稳健防风控(推荐)」**）与运行时间窗口（UTC+8）。
2. **页签 ②「通知与自动化」**：
   - 勾选抢到后的动作（自动打开浏览器、桌面通知、提示音、语音播报），按需开启 Webhook（支持飞书、钉钉、企业微信、Discord、ntfy、Bark、Telegram）并可点击 **「测试通知」** 验通。
   - 按需开启抢卡后自动化流水线（挂载 Drive、自动 `pip install`、执行初始化脚本/笔记本）。
3. **页签 ③「守护与高级」**：
   - 按需开启 **「抢卡成功后自动开启保活心跳」**、**「保活确认会话已释放时自动重新抢卡」**、**「抢卡成功后自动开启防空烧监护」**（实机抢卡后会自动错峰 3 秒 / 12 秒启动，防止并发冲撞）、释放后云端核验真关机与 `[?]` 孤儿会话解绑。
   - **重要认证提示**：个人 Google 账号使用 **`默认(空)`** 或 **`oauth2`** 即可，**切勿选择 `adc`**（仅限已配置 `gcloud auth application-default login` 的云环境）。界面已禁用关闭态下拉框滚轮切换以防止误改。
4. **页签 ④「配置方案与界面」**：
   - 可将当前整套设置 **「另存为新名称...」** 到 `profiles/`（支持多个账号/机型独立方案切换），也可切换浅色/深色主题、窗口置顶及日志字号。
5. **右侧「活跃会话与控制」面板**：
   - 顶部工具栏：**`刷新`**、**`查配额`**、**`新建 CPU`**、**`OAuth 登录`**、**`SSH 密钥`**（一键生成与现有 `id_rsa` 共存的 Ed25519 公钥）。
   - **选中会话与实时笔记状态条**：刷新或抢卡成功后仅 1 个会话时会自动选中（多人多卡亦可手动点选，刷新列表保留选中行）。选中栏右侧显示实时笔记状态徽章，下方集成 **`📋 笔记控制台`**（打开双栏调试窗：左侧提供可折叠 `# @param` 参数卡片与单单元独立 `▶ 运行` / `⏹ 停止` / `▶ 启动监控` 按钮，支持 **`▶ 运行勾选单元`**、**`🌐 打开笔记手动运行`**、**`⏹ 停止当前执行`** 发送 SIGINT 真中断及 **「忙时自动中断」** 开关；右侧集成 **「📟 实时内核输出」** 与 **「📊 实时性能监控面板」**，自动捕获外部公网 API）、**`🔄 查状态`** 与 **`📋 复制 API`**。
   - 会话列表与三行操作栏：
     - **连接与运行**：**`🌐 网页打开`**（只读接入，不附加 `#colab_auto_run=1`）、**`查看笔记运行情况`**（打开调试控制台查看状态与远端输出，不重复触发运行）、**`复制链接`**（复制直连地址，不附加 `#colab_auto_run=1`）、**`SSH 终端`**（自动应用 403 WebSocket 补丁）、**`释放会话`**。
     - **运维与监护**：**`健康探针`**、**`GPU 遥测`**、**`保活心跳`**、**`防空烧`**、**`重启内核`**；底部监护状态栏同时显示当前会话**已运行时长与参考 CU 消耗估算**。
     - **工作区与开发**：**`文件传输`**（非模态远程文件管理器：目录浏览 `/content`、上传、下载与二次确认删除）、**`VS Code SSH`**（自定义端口转发如 `6006, 8888`、预览/复制配置、幂等写入 `~/.ssh/config` 并一键拉起 VS Code Remote-SSH）、**`导出历史`**（将 `colab exec` 执行记录导出为 `.ipynb` / `.md` / `.txt` / `.jsonl`）。
   - 底部日志区支持按 **`全部 / 仅告警与错误 / 仅成功`** 过滤与导出日志文件（**导出文件默认自动脱敏**临时隧道地址、Drive 笔记本 ID、本机用户路径与 Token；「📋 复制 API」「🌐 访问检测」仅写入剪贴板/浏览器而不在日志中留下明文公网 URL）；所有报错与告警均写入日志区与调试窗（不弹阻断式错误框）。

---

## 核心模块与技术机制详解

### 打开后自动运行笔记（内核执行与浏览器油猴脚本双方案）

> 为什么 Colab URL 没有原生自动运行参数？Google Colab 网页端出于安全限制，不接受类似 `?autorun=1` 的参数在打开页面后自动运行代码。因此 `colab-auto` 提供了「内核直接执行」与「浏览器油猴脚本」两套方案。

1. **内核直接执行（`kernel` 模式，免插件）**
   - 在**抢卡成功后自动运行**或在调试控制台中点击 **「▶ 运行勾选单元」** / 单元卡片 **「▶ 运行」** 时，由 [`colab_notebook_runner.py`](colab_notebook_runner.py) 先经运行时代理执行 `BUSY`/`NOT_FOUND`/`AUTH_ERROR` 秒级预检（勾选「忙时自动中断」时可先发送 SIGINT 并轮询恢复后继续），再通过 `colab exec` Jupyter 内核通道执行代码/单元格（主界面「查看笔记运行情况」仅用于只读查看与打开控制台，不会自动重跑）：
     - **VM 路径**：`/content/xxx.ipynb`、`/content/xxx.py`、`/drive/MyDrive/xxx.ipynb` 直接在云端环境执行（执行 `.ipynb` 单元时包裹在局部函数隔离全局命名空间并使用 `store_history=False`；遇到 `/content/drive/` 或 `/drive/` 时自动等待最多 10 秒以待挂载刷盘）。
     - **本地 `.ipynb` / `.py` 文件**：通过 `TemporaryDirectory` 复制临时副本执行并在结束后自动清理，不污染源文件。
     - **公开 GitHub / Gist 链接**：支持 `github.com/.../blob/...` 自动转 `raw.githubusercontent.com`，以及 `colab.research.google.com/gist/...`、`gist.github.com/...` 自动转 `gist.githubusercontent.com/.../raw` 获取并执行。
     - **单元跳过与容错执行**：单元 `metadata.tags` 含 `skip-autorun` 或源码含 `# colab-auto: skip`（不区分大小写）时自动跳过（本地 `.ipynb` 仅过滤临时副本，不修改原文件）；开启 `continue_on_error`（GUI 勾选框或 CLI `--auto-run-continue-on-error`）后单单元报错会记录并继续执行后续单元；底层 `_exec_colab_subcommand` 遇到 `502`/`503`/`504`/连接重置等瞬态错误自动重试 1 次。
     - **私有 Google Drive 笔记说明**：因 `google-colab-cli` 默认 OAuth 作用域受限为 `drive.file`，内核通道无法匿名或直接下载他人/私人 Google Drive 笔记本。当配置为 `kernel`、路径为空、目标为 Drive 链接时，仅在**抢卡成功自动运行**（开启 `open_browser`）时自动附加 `#colab_auto_run=1` 并在浏览器打开，由油猴脚本接管自动运行；手动选中已有会话执行「查看笔记运行情况」「🌐 网页打开」或「复制链接」时不会附加 `#colab_auto_run=1`。
2. **浏览器油猴脚本（`browser_script` 模式，网页 UI 全部运行 + 网页端防断连）**
   - 打开浏览器时在 URL 末尾追加 `#colab_auto_run=1` 锚点（[`colab_session_binder.py`](colab_session_binder.py) 会自动清理该锚点，不影响 `nbh` 绑定哈希计算）。
   - 将 [`colab_autorun.user.js`](colab_autorun.user.js)（**v1.3.0**）导入 Tampermonkey / Violentmonkey 后，脚本在 `document-start` 捕获并移除 hash 标记，O(1) 短路穿透 Shadow DOM 等待最多 `60` 秒（含 `10` 秒连接宽限）至编辑器与运行时就绪；触发前先校验 `isNotebookAlreadyRunning()` 防止重复重跑，随后触发全部运行并进入 `12` 秒确认窗口（自动确认「不受信任笔记本 / Run anyway / 仍然运行」弹窗，严格跳过 CAPTCHA 与无 GPU 提示框；若 `3.5` 秒仍未运行则自动升级回退一次），同时展示 4 秒自动消失的右下角状态浮层并维持 `55~70s` 抖动防断连保活。
3. **双重模式（`both`）**
   - 先通过内核执行指定笔记，同时在浏览器链接末尾附带 `#colab_auto_run=1`。

### 抢卡效率、防风控与运行期可靠性保护

- **分层防风控节流 ([`colab_grab_guard.py`](colab_grab_guard.py))**：
  - 支持型号间随机抖动（`[0.6x, 1.4x] * inter_gpu_delay_sec`）与轮询随机抖动（`[0, poll_jitter_sec]`）。
  - 错误分级处理（`classify_assign_error`）：`auth` / `rate_limit` / `notebook_conflict` 立即中止本轮避免硬撞；`too_many_sessions` (412) 与 `not_entitled` 触发单型号冷却；常规 `capacity` 无卡整轮失败才叠加自适应指数退避。
  - 支持滚动 1 小时最大尝试次数控制（`max_attempts_per_hour`）。
- **Proxy 快路径、SSH 冷却与保活/防空烧 ([`colab_auto_ops.py`](colab_auto_ops.py))**：
  - **Proxy 直连快路径**：`probe_session_health` 在本地 `sessions.json` Token 距离过期 ≥ 6 分钟时跳过冷启动 `colab status` 子进程，直接探测运行时代理 `/api/kernels` 与 `/api/sessions`；失败或临近过期时自动回退标准 `colab status` 刷新流程。
  - **SSH 遥测自适应冷却**：`query_gpu_telemetry` 对连续 ≥ 2 次 SSH 超时/异常的会话设置 180 秒冷却窗口（有界 64 条防泄露），期间优先通过运行时代理识别 `BUSY` 内核并直接跳过 20 秒 SSH 等待。
  - 保留 `sessions.json` 3 次短重试、XSSI `)]}'` 剥离、`_SSH_OPS_LOCK` 跨线程串行保护与超时后代理 `BUSY` 二次核查。
- **并发非阻塞通知与 CLI 快捷配置 ([`colab_gpu_grabber.py`](colab_gpu_grabber.py))**：
  - `notify_success` 先同步执行复制链接与打开浏览器，随后通过线程池并发派发音效、TTS、桌面通知、Webhook 与自定义命令，显著压缩多渠道通知等待时间。
  - 支持 `--export-ssh-config [SESSION]` 与 `--ssh-forward-ports SPEC` 一键输出可写入 `~/.ssh/config` 的 Remote-SSH 配置块。
- **HTTP 403 WebSocket `Origin` 补丁与 Remote-SSH ([`colab_ssh_helper.py`](colab_ssh_helper.py))**：
  - 针对 `google-colab-cli 0.8.0` 建立 `/colab/ssh` WebSocket 隧道默认未传 `suppress_origin=True` 导致 403 握手失败的问题，`--patched-ssh` 仅在内存中对 `websocket.WebSocket.connect` 与 `colab_cli.commands.ssh._proxy_command` 进行幂等包装，绝不修改 `.venv` 第三方包源码；同时为 VS Code Remote-SSH 提供 `LocalForward` 端口解析与定界块原子更新 `~/.ssh/config`。
- **长时驻留资源与防抖优化 ([`colab_auto_gui.py`](colab_auto_gui.py))**：
  - 表单输入对等效 CLI 预览与频率估算启用 **80ms 防抖**（配置加载与快捷键仍即时刷新）；只读文本框 `undo=False`、`O(1)` 行计数裁剪、`20000` 条日志镜像、`4096` 上限保序有界事件队列、32 条有界会话计时/CU 估算缓存、单飞锁 `_inflight_tasks`、`run_subprocess_managed` 200KB 尾流与跨平台进程树清理，以及 `shutdown()` 全量定时器/追踪器/弹窗销毁。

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
| 自动运行提示私有 Drive 笔记本 `drive.file` 权限受限 | CLI OAuth 仅授权读取本工具创建的文件，无法匿名下载私有 Drive 笔记 | 选择本地 `.ipynb`/`.py` 文件、填挂载后的 `/content/drive/...` 路径，或启用 **「浏览器油猴脚本」** 模式（开启「浏览器打开」时 `kernel` 模式抢卡自动运行也会自动附加 `#colab_auto_run=1` 接力；手动查看已有会话不会附加） |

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

# 9. 导出 VS Code Remote-SSH 配置（含端口转发）与开启报错容错/断连重抢
.\start.cmd --export-ssh-config --ssh-forward-ports "6006, 8888, 7860:7860"
.\start.cmd --auto-run-notebook --auto-run-file .\train.ipynb --auto-run-continue-on-error --auto-regrab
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
| `--auto-run-cells` | 空（全部有效单元） | 仅自动运行指定 1 起始代码单元编号（如 `1`、`1,2`、`1-3`） |
| `--auto-run-continue-on-error` / `--auto-regrab` | 关闭 / 关闭 | 内核执行单单元报错时继续后续单元；保活确认会话已释放时自动重新抢卡 |
| `--export-ssh-config [SESSION]` / `--ssh-forward-ports SPEC` | 无 / 空 | 输出可写入 `~/.ssh/config` 的 VS Code Remote-SSH 配置块（支持端口转发如 `6006, 8888`） |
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
├── colab_auto_ops.py             # Proxy 快路径、SSH 冷却、文件传输、历史导出、防空烧与真关机
├── colab_session_binder.py       # 原生笔记本 nbh 哈希绑定与 /api/sessions 预注册
├── colab_grab_guard.py           # 防风控节流 Pacer 与受控子进程管理
├── colab_notebook_runner.py      # 内核直跑（含 GitHub/Gist/跳过标记）与浏览器自动运行辅助
├── colab_ssh_helper.py           # SSH 诊断、Ed25519 生成、VS Code Remote-SSH 配置与 403 补丁
├── colab_autorun.user.js         # Tampermonkey/Violentmonkey 自动运行与防断连脚本 (v1.3.0)
├── colab_auto_config.example.json# 全脱敏默认配置模板（可复制为 colab_auto_config.json 使用）
├── CHANGELOG.md                  # 中文版本更新日志（v1.0.0 ~ v2.1.1）
├── gui.cmd / start.cmd / colab.cmd# Windows 启动与快捷 CLI 入口
├── pyproject.toml / uv.lock      # Python >= 3.12 与 google-colab-cli >= 0.8.0 依赖锁定
└── .gitignore                    # 排除 .venv/、colab_auto_config.json、session_bindings.json、session_notebook_states.json、profiles/
```

---

## 隐私与安全说明

- **本地配置与日志导出隔离**：实际使用的 `colab_auto_config.json`（含个人 Drive 链接、Webhook 密钥）、`profiles/*.json`、`session_bindings.json`、`session_notebook_states.json` 与 `.venv/` 均已写入 `.gitignore`；`--doctor`、`--webhook` 日志与 GUI **「导出日志...」** 均会自动对代理凭据、运行时 Token、临时公网隧道 URL、Drive 笔记本 ID 与本机用户路径做 `<REDACTED>` 脱敏处理，「📋 复制 API」亦不会将明文隧道地址写入日志。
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
- **Google LLC / `colab-vscode`** — [`googlecolab/colab-vscode`](https://github.com/googlecolab/colab-vscode)（Apache-2.0 License）
  感谢官方 VS Code 扩展在 Colab Remote-SSH 集成、端口转发与远程工作区开发体验方面的优秀思路启发。
- **`colab-ssh` 开源项目**
  感谢在 Colab 远程 SSH 隧道构建、本地端口转发以及便捷远程开发工作流方面的设计思路启发。
