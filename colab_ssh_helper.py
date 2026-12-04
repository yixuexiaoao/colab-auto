#!/usr/bin/env python3
"""SSH prerequisite diagnostics, Ed25519 keygen, error remediation, and 403-patched CLI wrapper.

Pure Python standard library at import time (plus `colab_gpu_grabber` helpers);
`websocket` and `colab_cli` are imported lazily only when `run_patched_colab_ssh` runs.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from typing import Callable

import colab_gpu_grabber as grabber

_HELPER_PATH = Path(__file__).resolve()
_SUPPORTED_PUBKEY_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("id_ed25519.pub", "ed25519"),
    ("id_ecdsa.pub", "ecdsa"),
)


@dataclass(frozen=True)
class SshPrereqStatus:
    """Read-only prerequisite status for `colab ssh`."""

    ssh_bin: str | None
    ssh_keygen_bin: str | None
    pubkey_path: str | None
    key_type: str | None
    rsa_only_detected: bool
    ready: bool
    summary: str
    remediation: str


def _resolve_ssh_dir(ssh_dir: Path | str | None) -> Path:
    if ssh_dir is None:
        return Path("~/.ssh").expanduser()
    return Path(ssh_dir).expanduser()


def check_ssh_prerequisites(
    *,
    ssh_dir: Path | str | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> SshPrereqStatus:
    """Check local OpenSSH binaries and supported public keys without modifying disk."""
    target_dir = _resolve_ssh_dir(ssh_dir)
    ssh_bin = which_fn("ssh")
    ssh_keygen_bin = which_fn("ssh-keygen")

    pubkey_path: str | None = None
    key_type: str | None = None
    for filename, ktype in _SUPPORTED_PUBKEY_CANDIDATES:
        candidate = target_dir / filename
        try:
            if candidate.is_file() and candidate.read_text(encoding="utf-8", errors="replace").strip():
                pubkey_path = str(candidate)
                key_type = ktype
                break
        except OSError:
            continue

    rsa_only_detected = False
    if pubkey_path is None:
        try:
            rsa_only_detected = (target_dir / "id_rsa.pub").is_file() or (
                target_dir / "id_rsa"
            ).is_file()
        except OSError:
            rsa_only_detected = False

    ready = bool(ssh_bin) and (pubkey_path is not None)

    if ready:
        extra = "" if ssh_keygen_bin else "（未检测到 ssh-keygen，不影响已有公钥连接）"
        summary = f"SSH 就绪 ({key_type}: {pubkey_path}){extra}"
        remediation = ""
    elif not ssh_bin and pubkey_path is None:
        rsa_note = "；仅检测到 id_rsa（colab-cli 不支持 RSA）" if rsa_only_detected else ""
        summary = f"未检测到 ssh 客户端且缺少可用 SSH 公钥（id_ed25519.pub/id_ecdsa.pub）{rsa_note}"
        remediation = (
            "请先安装/启用 OpenSSH 客户端（Windows 可选功能），并点击顶部「SSH 密钥」一键生成 "
            "Ed25519 密钥（或执行 ssh-keygen -t ed25519）；探针与 GPU 遥测将自动使用 colab exec 内核通道。"
        )
    elif not ssh_bin:
        summary = f"未检测到 ssh 客户端，但已存在公钥 ({key_type}: {pubkey_path})"
        remediation = (
            "请安装或启用 OpenSSH 客户端并确保 ssh 在 PATH 中；"
            "健康探针与 GPU 遥测当前将自动使用 colab exec 内核通道。"
        )
    elif rsa_only_detected:
        summary = "仅检测到 RSA 密钥（id_rsa/id_rsa.pub），google-colab-cli 与服务端不支持 ssh-rsa"
        remediation = (
            "请点击顶部「SSH 密钥」一键生成 id_ed25519（或执行 ssh-keygen -t ed25519）；"
            "注意 RSA 密钥不受支持，探针与 GPU 遥测会自动回退到 colab exec 内核通道。"
        )
    else:
        summary = f"未在 {target_dir} 检测到可用 SSH 公钥（id_ed25519.pub 或 id_ecdsa.pub）"
        remediation = (
            "请点击顶部「SSH 密钥」一键生成（或在终端执行 ssh-keygen -t ed25519）；"
            "探针与 GPU 遥测当前已自动回退到 colab exec 内核通道。"
        )

    return SshPrereqStatus(
        ssh_bin=ssh_bin,
        ssh_keygen_bin=ssh_keygen_bin,
        pubkey_path=pubkey_path,
        key_type=key_type,
        rsa_only_detected=rsa_only_detected,
        ready=ready,
        summary=summary,
        remediation=remediation,
    )


def generate_ed25519_ssh_key(
    *,
    ssh_dir: Path | str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    which_fn: Callable[[str], str | None] = shutil.which,
    timeout: float = 20.0,
) -> tuple[bool, str | None, str]:
    """Generate an Ed25519 SSH key pair without ever overwriting existing key files."""
    target_dir = _resolve_ssh_dir(ssh_dir)
    priv_path = target_dir / "id_ed25519"
    pub_path = target_dir / "id_ed25519.pub"

    if priv_path.exists() or pub_path.exists():
        existing_pub = str(pub_path) if pub_path.is_file() else None
        return (
            False,
            existing_pub,
            f"已存在 Ed25519 密钥文件（严禁覆盖已有密钥）：{existing_pub or priv_path}",
        )

    keygen_bin = which_fn("ssh-keygen")
    if not keygen_bin:
        return (
            False,
            None,
            "未找到 ssh-keygen 可执行文件，请先在系统安装/启用 OpenSSH 客户端后重试。",
        )

    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, None, f"创建 SSH 目录失败 ({target_dir}): {exc}"

    cmd = [
        keygen_bin,
        "-t",
        "ed25519",
        "-N",
        "",
        "-C",
        "colab-auto",
        "-f",
        str(priv_path),
    ]
    kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    flags = grabber._subprocess_creationflags(runner)
    if flags:
        kwargs["creationflags"] = flags

    try:
        proc = runner(cmd, **kwargs)
    except subprocess.TimeoutExpired:
        return False, None, f"执行 ssh-keygen 生成密钥超时 ({timeout:g}s)"
    except OSError as exc:
        return False, None, f"启动 ssh-keygen 失败: {exc}"

    if proc.returncode != 0:
        summary = grabber._summarize_output(proc.stdout or "", proc.stderr or "")
        return False, None, f"生成 Ed25519 SSH 密钥失败 (退出码 {proc.returncode}): {summary}"

    if runner is subprocess.run and not pub_path.is_file():
        return False, None, f"ssh-keygen 执行完成但未生成公钥文件: {pub_path}"

    return True, str(pub_path), f"已生成 Ed25519 SSH 公钥: {pub_path}"


def diagnose_ops_error(error_text: str, *, context: str = "") -> str:
    """Map an operational error message/output to concise, actionable Chinese remediation."""
    text = error_text.strip() if isinstance(error_text, str) else ""
    ctx = context.strip().lower() if isinstance(context, str) else ""
    lowered = text.lower()

    if not text and not ctx:
        return ""

    # 0. Busy kernel skipped exec telemetry / already-active SSH session limit
    if "kernel_busy" in lowered or "内核正在运行笔记代码" in lowered:
        return ""

    if "already-active-session" in lowered:
        return (
            "Colab SSH 隧道存在并发连接数限制，避免同时开启多个交互 SSH 或重复探针；"
            "保活心跳已默认使用运行时代理 HTTP 心跳（不占用 SSH 连接），关闭多余终端后重试即可。"
        )

    # 1. Unsupported RSA key
    if any(
        tok in lowered
        for tok in ("unsupported key type", "ssh-rsa", "id_rsa", "rsa 密钥", "rsa密钥")
    ):
        return (
            "colab-cli 与 Colab 服务端不支持 RSA (ssh-rsa) 密钥，请点击顶部「SSH 密钥」一键生成 "
            "Ed25519 密钥或执行 ssh-keygen -t ed25519；健康探针与遥测可自动回退 colab exec 内核通道。"
        )

    # 2. Missing SSH public key / exit code 255 / publickey failure
    if any(
        tok in lowered
        for tok in (
            "no ssh public key",
            "missing pubkey",
            "failed to derive public key",
            "permission denied (publickey)",
            "退出码 255",
            "exit code 255",
            "returncode 255",
        )
    ):
        return (
            "缺少有效 Ed25519/ECDSA SSH 公钥或 SSH 握手退出 255：请点击顶部「SSH 密钥」一键生成"
            "（或执行 ssh-keygen -t ed25519，不支持 RSA）；探针与遥测会自动回退至 colab exec 内核通道，"
            "交互终端请使用内置「SSH 终端」补丁入口。"
        )

    # 3. Private Google Drive notebook / drive.file scope restriction (before OAuth/403/not found)
    if any(
        tok in lowered
        for tok in (
            "无法直接下载私有 google drive 笔记本",
            "drive.file",
        )
    ):
        return (
            "无法直接下载私有 Google Drive 笔记本：因安全权限限制（drive.file 作用域仅允许访问由应用创建/打开的文件），"
            "请改用本地 .ipynb 副本、Drive 挂载路径（如 /content/drive/...），或切换「浏览器油猴脚本」自动运行模式。"
        )

    # 3.5 Google Cloud Application Default Credentials (ADC) missing (--auth adc)
    if any(
        tok in lowered
        for tok in (
            "application default credentials",
            "default credentials were not found",
            "no valid default credentials",
            "set-up-adc",
            "gcloud auth application-default",
        )
    ):
        return (
            "当前认证模式为 ADC（--auth adc），但本机未配置 Google Cloud ADC 凭据："
            "普通个人账号请在「高级与配置 -> 认证模式 (--auth)」切回「默认(空)」或「oauth2」（勿选 adc），"
            "然后重新点击「刷新会话」或「查询配额」；若确需使用 ADC，请先运行 gcloud auth application-default login。"
        )

    # 4. OAuth / credential expiry (401 / invalid_grant / interactive login prompt)
    if any(
        tok in lowered
        for tok in (
            "invalid_grant",
            "refresherror",
            "401 unauthorized",
            "not authenticated",
            "please visit this url",
            "authorization code",
            "eoferror",
            "oauth",
            "认证失败",
            "未登录",
        )
    ):
        return (
            "OAuth 凭据已过期或未完成授权：请点击工具栏「OAuth 登录」（或在终端运行 colab sessions）"
            "重新完成浏览器登录授权后重试。"
        )

    # 5. Rate limit / dynamic quota / anti-flag protection (429 / usage limit / captcha)
    if any(
        tok in lowered
        for tok in (
            "429",
            "usage limit",
            "cannot currently connect to a gpu",
            "quota exceeded",
            "too many requests",
            "captcha",
            "verify you are human",
        )
    ):
        return (
            "触发 Colab 限流或动态配额风控：建议开启「防风控节流」并调高轮询间隔与随机抖动，"
            "释放闲置会话后等待动态配额冷却恢复。"
        )

    # 6. Concurrent session cap / accelerator precondition failed (412 / TooManyAssignmentsError)
    if any(
        tok in lowered
        for tok in (
            "412",
            "too many active sessions",
            "precondition failed",
            "toomanyassignmentserror",
        )
    ):
        return (
            "当前并发会话已达上限或该加速型号受限 (412)：建议先「刷新会话」并释放多余会话，"
            "或启用「分型号冷却」自动跳过受限型号并错峰重试。"
        )

    # 7. HTTP 403 / WebSocket Origin / SSH tunnel handshake failures
    if any(
        tok in lowered
        for tok in (
            "403",
            "forbidden",
            "/colab/ssh",
            "suppress_origin",
            "websocket",
            "proxycommand",
            "kex_exchange_identification",
        )
    ):
        if ctx in ("create_cpu", "restart_kernel", "post_grab") and "ssh" not in lowered and "websocket" not in lowered:
            return (
                "请求被服务端拒绝 (HTTP 403)：请尝试点击「OAuth 登录」重新授权，并确认当前账号配额与权限正常。"
            )
        return (
            "google-colab-cli 0.8.0 默认未传 suppress_origin=True 易触发 /colab/ssh HTTP 403 握手拒绝，"
            "或 ProxyCommand 隧道异常：请使用内置「SSH 终端」补丁入口（--patched-ssh），或直接使用 "
            "colab exec 内核通道；若同时伴随凭据失效，请运行「OAuth 登录」。"
        )

    # 8. nvidia-smi / GPU-only telemetry errors (must precede generic "not found" checks)
    if any(
        tok in lowered
        for tok in (
            "nvidia-smi",
            "no devices were found",
            "nvidia driver",
            "无 gpu",
            "非gpu",
        )
    ) or (
        ctx in ("telemetry", "idle_guard", "")
        and any(tok in lowered for tok in ("cpu", "tpu"))
        and "create cpu" not in lowered
        and "创建 cpu" not in lowered
    ):
        return (
            "nvidia-smi 仅 GPU 运行时可用（CPU / TPU 无 NVIDIA 驱动与功耗读数）：请确认选中会话为 GPU 型号，"
            "或等待内核完全启动后重试。"
        )

    # 9. Missing ssh / colab binary (must precede session-not-found)
    if any(
        tok in lowered
        for tok in (
            "未找到可执行文件",
            "filenotfounderror",
            "winerror 2",
            "not recognized",
            "command not found",
            "no such file or directory",
        )
    ):
        return (
            "未找到所需可执行文件：请检查虚拟环境 .venv 与 colab_bin 路径设置（或点击「环境自检」排查），"
            "如需 SSH 请确认系统已安装 OpenSSH 客户端。"
        )

    # 10. Orphan [?] or missing/lost session
    if (
        any(
            tok in lowered
            for tok in (
                "孤儿会话",
                "会话名无效",
                "[?]",
                "no active sessions",
                "会话不存在",
                "已释放",
                "appears to be lost",
            )
        )
        or re.search(r"session\s+['\"]?[^'\"\n]+['\"]?\s+not\s+found", lowered)
        or (
            "not found" in lowered
            and "command not found" not in lowered
            and "nvidia-smi" not in lowered
            and ctx != "telemetry"
        )
    ):
        return (
            "云端会话可能已释放或为孤儿会话（[?] 缺少本地记录）：请点击「刷新会话」核对状态；"
            "孤儿会话无法按会话名执行探针/SSH/保活，建议「释放会话」后重新分配或在浏览器打开控制台核对。"
        )

    # 11. Timeouts & transient HTTP errors (502/503/proxy)
    if any(tok in lowered for tok in ("超时", "timeout", "timed out", "502", "503", "proxy", "连接")):
        if ctx == "create_cpu":
            return (
                "创建 CPU 会话超时或遇到临时限流：请先点击「刷新会话」确认云端是否已分配成功，"
                "再检查本地代理环境变量（HTTP_PROXY/HTTPS_PROXY）或稍后重试。"
            )
        if ctx == "restart_kernel":
            return (
                "重启内核超时或连接中断：请先运行「健康探针」与「刷新会话」确认会话存活，必要时释放并重建运行时。"
            )
        if ctx == "post_grab":
            return (
                "抢卡后自动化步骤失败或超时：请确认会话仍在线；挂载 Drive 可能需要网页端授权，"
                "安装依赖或脚本执行可适当调大「超时(秒)」配置。"
            )
        if ctx == "telemetry":
            return (
                "GPU 遥测超时或隧道未响应：请检查网络/代理配置并点击「健康探针」确认内核存活，"
                "注意 nvidia-smi 仅 GPU 运行时可用。"
            )
        return (
            "网络/隧道超时或连接波动：请检查代理配置（HTTP_PROXY/HTTPS_PROXY）与会话状态；"
            "若仅 SSH 通道受阻，健康探针与遥测会自动尝试 colab exec 内核通道。"
        )

    # 9. Context-specific fallback
    context_fallbacks = {
        "probe": (
            "请先点击「刷新会话」确认会话在线；若 SSH 不可用请点击顶部「SSH 密钥」生成 Ed25519 密钥"
            "（不支持 RSA），或直接依赖 colab exec 内核通道探测；若认证失效请运行「OAuth 登录」。"
        ),
        "telemetry": (
            "请确认选中会话为 GPU 运行时（nvidia-smi 仅 GPU 可用），并点击「健康探针」确认内核就绪；"
            "如 SSH 未配置可自动通过 colab exec 采集。"
        ),
        "keep_alive": (
            "保活心跳检测异常：请点击「刷新会话」核对云端状态，必要时重新「OAuth 登录」或重建会话。"
        ),
        "idle_guard": (
            "防空烧监护异常：请检查「刷新会话」确认 GPU 会话仍存活并核对代理网络，或点击「环境自检」排查。"
        ),
        "restart_kernel": (
            "重启内核异常：请点击「刷新会话」与「健康探针」确认会话未释放，若认证失效请运行「OAuth 登录」。"
        ),
        "create_cpu": (
            "创建 CPU 会话异常：请先「刷新会话」避免重复占用，检查配额与「OAuth 登录」状态后重试。"
        ),
        "post_grab": (
            "抢卡后自动化异常：请检查日志详细输出、本地脚本路径及会话在线状态；Drive 挂载需确保账号已授权。"
        ),
    }
    return context_fallbacks.get(ctx, "")


def append_remediation(message: str, raw_error: str = "", *, context: str = "") -> str:
    """Append `解决办法：...` once while keeping `message` intact as the leading substring."""
    msg = "" if message is None else str(message)
    if "解决办法：" in msg or "解决办法:" in msg:
        return msg
    raw = "" if raw_error is None else str(raw_error)
    diag_source = f"{msg}\n{raw}".strip() if raw.strip() else msg
    advice = diagnose_ops_error(diag_source, context=context).strip()
    if not advice:
        return msg
    if not msg:
        return f"解决办法：{advice}"
    return f"{msg} | 解决办法：{advice}"


def _resolve_console_python(colab_bin: str = "colab") -> str:
    """Resolve a console Python executable (avoiding `pythonw.exe` on Windows)."""
    candidates: list[Path] = []
    if colab_bin and colab_bin != "colab":
        bin_path = Path(colab_bin)
        if bin_path.name.lower() == "colab.cmd":
            venv_dir = bin_path.parent / ".venv"
            candidates.extend(
                [
                    venv_dir / "Scripts" / "python.exe",
                    venv_dir / "bin" / "python",
                ]
            )
        else:
            candidates.extend(
                [
                    bin_path.parent / "python.exe",
                    bin_path.parent / "python",
                    bin_path.parent / "python3",
                ]
            )

    local_venv = _HELPER_PATH.parent / ".venv"
    candidates.extend(
        [
            local_venv / "Scripts" / "python.exe",
            local_venv / "bin" / "python",
            local_venv / "bin" / "python3",
        ]
    )

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    exe_path = Path(sys.executable)
    if sys.platform == "win32" and exe_path.name.lower() == "pythonw.exe":
        console_sibling = exe_path.with_name("python.exe")
        if console_sibling.is_file():
            return str(console_sibling)
    return sys.executable


def build_ssh_wrapper_cmd(
    colab_bin: str,
    subcommand_args: list[str],
    global_opts: grabber.GlobalCliOptions | None = None,
) -> list[str]:
    """Build a command invoking `colab_ssh_helper.py --patched-ssh` with 403 Origin patches."""
    python_exe = _resolve_console_python(colab_bin)
    cmd = [python_exe, str(_HELPER_PATH), "--patched-ssh"]
    if global_opts is not None:
        if global_opts.auth:
            cmd.extend(["--auth", global_opts.auth])
        if global_opts.config:
            cmd.extend(["--config", global_opts.config])
        if global_opts.public_api:
            cmd.append("--public-api")
    cmd.extend(subcommand_args)
    return cmd


def _apply_ssh_monkeypatches() -> None:
    """Apply in-memory patches for `websocket.WebSocket.connect` and `colab_cli.commands.ssh._proxy_command`."""
    import websocket

    original_connect = websocket.WebSocket.connect
    if not getattr(original_connect, "_colab_auto_ssh_patched", False):

        def _patched_ws_connect(self, url, **options):
            if isinstance(url, str) and "/colab/ssh" in url and "suppress_origin" not in options:
                options["suppress_origin"] = True
            return original_connect(self, url, **options)

        _patched_ws_connect._colab_auto_ssh_patched = True  # type: ignore[attr-defined]
        websocket.WebSocket.connect = _patched_ws_connect  # type: ignore[method-assign]

    try:
        from colab_cli.commands import ssh as ssh_cmd
    except ImportError:
        return

    original_proxy_command = getattr(ssh_cmd, "_proxy_command", None)
    if original_proxy_command is not None and not getattr(
        original_proxy_command, "_colab_auto_proxy_patched", False
    ):

        def _patched_proxy_command(session, identity, mode: str) -> str:
            from colab_cli.common import state

            python_exe = _resolve_console_python()
            argv = [python_exe, str(_HELPER_PATH), "--patched-ssh"]
            if state.auth_provider is not ssh_cmd.AuthProvider.OAUTH2:
                argv += ["--auth", state.auth_provider.value]
            if state.config_path:
                argv += ["--config", os.path.abspath(state.config_path)]
            argv += ["ssh", "--proxy-mode", "-s", session.name]
            if identity:
                argv += ["--identity", identity]
            argv += ["--colab-internal-mode", mode]
            if sys.platform == "win32":
                return subprocess.list2cmdline(argv)
            return shlex.join(argv)

        _patched_proxy_command._colab_auto_proxy_patched = True  # type: ignore[attr-defined]
        ssh_cmd._proxy_command = _patched_proxy_command  # type: ignore[assignment]


def run_patched_colab_ssh(argv: list[str] | None = None) -> int:
    """Apply in-memory WebSocket/ProxyCommand 403 workarounds and invoke `colab_cli.cli`."""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    has_patched_flag = bool(raw_args and raw_args[0] == "--patched-ssh")
    cli_args = raw_args[1:] if has_patched_flag else raw_args

    if not has_patched_flag and (not cli_args or cli_args[0] in ("-h", "--help")):
        stream = sys.stdout if cli_args else sys.stderr
        print(
            "Usage: colab_ssh_helper.py --patched-ssh [COLAB_GLOBAL_OPTS] ssh [SSH_ARGS...]",
            file=stream,
        )
        return 0 if cli_args else 2

    _apply_ssh_monkeypatches()
    from colab_cli import cli as colab_cli_app

    prev_argv = sys.argv
    sys.argv = ["colab", *cli_args]
    try:
        colab_cli_app.main()
        return 0
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        if str(code):
            print(code, file=sys.stderr)
        return 1
    finally:
        sys.argv = prev_argv


if __name__ == "__main__":
    raise SystemExit(run_patched_colab_ssh())
