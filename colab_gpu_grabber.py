#!/usr/bin/env python3
"""Colab GPU grabber using google-colab-cli (`colab`).

Polls Colab with `COLAB_CLI_ASSIGN_RETRIES=0` every 30 seconds in L4 -> A100 -> G4
order, skips GPU models that already have active sessions, stops and notifies
immediately upon allocation, and only runs within configured Beijing Time
(UTC+8) windows (default: 06:00-11:00 and 14:00-20:00).
"""

from __future__ import annotations

import argparse
import concurrent.futures
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import inspect
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
import urllib.request
import webbrowser

if sys.platform == "win32":
    import winsound
else:
    winsound = None

BJT = timezone(timedelta(hours=8))
DEFAULT_GPUS = ("L4", "A100", "G4")
DEFAULT_INTERVAL = 30.0
DEFAULT_WINDOWS = ((6, 11), (14, 20))
DEFAULT_COLAB_HOST = "https://colab.research.google.com"
SUPPORTED_GPUS = frozenset({"T4", "L4", "G4", "A100", "H100"})
SUPPORTED_TPUS = frozenset({"V5E1", "V6E1"})
SUPPORTED_ACCELERATORS = SUPPORTED_GPUS | SUPPORTED_TPUS
WEBHOOK_PROVIDERS = (
    "auto",
    "feishu",
    "dingtalk",
    "wecom",
    "discord",
    "ntfy",
    "bark",
    "telegram",
    "generic",
)
SOUND_MODES = ("chime", "beep", "urgent")
DEFAULT_NOTIFY_TITLE_TEMPLATE = "Colab 抢卡成功：{gpu}"
DEFAULT_VOICE_TEXT_TEMPLATE = "Colab 抢卡成功，型号 {gpu}"

SESSION_LINE_RE = re.compile(
    r"^\[(?P<name>[^\]]+)\]\s+(?P<endpoint>\S+)\s+\|.*\bHardware:\s*(?P<hardware>[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
SHAPE_RE = re.compile(r"\bShape:\s*([^|]+)", re.IGNORECASE)
CREATING_SESSION_RE = re.compile(r"\[colab\]\s+Creating session '([^']+)'")
URL_RE = re.compile(r"https://\S+")
_COLAB_UPDATE_RUN_LINE_RE = re.compile(r"^\[colab\]\s+Run\s+'[^']+'\s+to\s+update\.?$")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

AUTH_ERROR_PATTERNS = (
    "eoferror",
    "please visit this url",
    "authorization code",
    "refresherror",
    "invalid_grant",
    "401 unauthorized",
    "403 forbidden",
    "not authenticated",
    "application default credentials",
    "default credentials were not found",
    "no valid default credentials",
    "set-up-adc",
)
TIMEOUT_ERROR_PATTERNS = (
    "timed out",
    "readtimeout",
    "connecttimeout",
    "timeouterror",
    "504",
    "gateway timeout",
)
RETRYABLE_ERROR_PATTERNS = (
    "429",
    "502",
    "503",
    "504",
    "connectionerror",
    "connection reset",
    "remote end closed",
    "temporarily unavailable",
)

_WINDOWS_VOICE_PS = (
    "Add-Type -AssemblyName System.Speech; "
    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
    "$s.Speak($env:COLAB_VOICE_TEXT); "
    "$s.Dispose()"
)

_WINDOWS_NOTIFY_PS = r"""
$title = $env:COLAB_NOTIFY_TITLE
$body = $env:COLAB_NOTIFY_BODY
$sent = $false
try {
    [void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime]
    [void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime]
    $tEsc = [System.Security.SecurityElement]::Escape($title)
    $bEsc = [System.Security.SecurityElement]::Escape($body)
    $xmlStr = "<toast><visual><binding template='ToastText02'><text id='1'>$tEsc</text><text id='2'>$bEsc</text></binding></visual></toast>"
    $doc = New-Object Windows.Data.Xml.Dom.XmlDocument
    $doc.LoadXml($xmlStr)
    $toast = [Windows.UI.Notifications.ToastNotification]::new($doc)
    $appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
    $sent = $true
} catch {
}
if (-not $sent) {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    $icon = New-Object System.Windows.Forms.NotifyIcon
    $icon.Icon = [System.Drawing.SystemIcons]::Information
    $icon.Visible = $true
    $icon.ShowBalloonTip(8000, $title, $body, [System.Windows.Forms.ToolTipIcon]::Info)
    Start-Sleep -Seconds 5
    $icon.Dispose()
}
"""


@dataclass(frozen=True)
class SessionInfo:
    """Active Colab server session parsed from `colab sessions`."""

    name: str
    endpoint: str
    hardware: str
    raw_line: str
    shape: str = ""


@dataclass(frozen=True)
class GrabSuccess:
    """Details of a newly allocated GPU runtime."""

    gpu: str
    session_name: str
    endpoint: str | None
    url: str | None
    recovered_after_timeout: bool = False
    reused_existing: bool = False
    bound_notebook: bool = False
    binding_note: str = ""


@dataclass(frozen=True)
class GlobalCliOptions:
    """Global options placed before google-colab-cli subcommands."""

    auth: str | None = None
    config: str | None = None
    public_api: bool = False


def now_bjt() -> datetime:
    """Return the current time in Beijing Time (UTC+8)."""
    return datetime.now(BJT)


def _format_bjt(dt: datetime | None = None) -> str:
    current = (dt or now_bjt()).astimezone(BJT)
    return current.strftime("%Y-%m-%d %H:%M:%S")


def log(
    message: str,
    *,
    clock: Callable[[], datetime] = now_bjt,
    level: str = "INFO",
    log_callback: Callable[[str, str], None] | None = None,
) -> None:
    """Print a timestamped log line in Beijing Time and/or forward to a callback."""
    ts = clock().astimezone(BJT).strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts} BJT] {message}"
    if sys.stdout is not None:
        try:
            print(line, flush=True)
        except OSError:
            pass
    if log_callback is not None:
        log_callback(level, line)


def _subprocess_creationflags(runner: object = subprocess.run) -> int:
    """Return CREATE_NO_WINDOW on Windows only when calling real subprocess.run."""
    if sys.platform == "win32" and runner is subprocess.run:
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return 0


def _emit_status(
    status_callback: Callable[[dict[str, object]], None] | None,
    payload: dict[str, object],
) -> None:
    if status_callback is not None:
        status_callback(payload)


def parse_gpus(spec: str) -> list[str]:
    """Parse and validate comma-separated GPU/TPU names while preserving order."""
    gpus: list[str] = []
    seen: set[str] = set()
    for raw in spec.split(","):
        item = raw.strip().upper()
        if not item:
            continue
        if item not in SUPPORTED_ACCELERATORS:
            supported = ", ".join(sorted(SUPPORTED_ACCELERATORS))
            raise ValueError(f"Unsupported accelerator {raw!r}; supported: {supported}")
        if item not in seen:
            seen.add(item)
            gpus.append(item)
    if not gpus:
        raise ValueError("Accelerator list cannot be empty")
    return gpus


def parse_windows(spec: str) -> list[tuple[int, int]]:
    """Parse Beijing Time hour windows like '6-11,14-20' into sorted tuples."""
    windows: list[tuple[int, int]] = []
    for raw in spec.split(","):
        part = raw.strip()
        if not part:
            continue
        if "-" not in part:
            raise ValueError(f"Invalid window {part!r}; expected start-end (e.g. 6-11)")
        start_s, end_s = part.split("-", 1)
        try:
            start = int(start_s.strip())
            end = int(end_s.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid window hours in {part!r}") from exc
        if not (0 <= start < end <= 24):
            raise ValueError(
                f"Window {part!r} must satisfy 0 <= start < end <= 24"
            )
        windows.append((start, end))
    if not windows:
        raise ValueError("Time windows cannot be empty")
    return sorted(windows)


def format_windows(windows: Sequence[tuple[int, int]]) -> str:
    """Format hour windows for human-readable display."""
    return ", ".join(f"{start:02d}:00-{end:02d}:00" for start, end in windows)


def is_in_window(dt: datetime, windows: Sequence[tuple[int, int]]) -> bool:
    """Return True if `dt` in Beijing Time falls inside any [start, end) window."""
    bjt = dt.astimezone(BJT)
    return any(start <= bjt.hour < end for start, end in windows)


def next_window_start(dt: datetime, windows: Sequence[tuple[int, int]]) -> datetime:
    """Return the earliest future window start datetime in Beijing Time."""
    bjt = dt.astimezone(BJT)
    day_start = bjt.replace(hour=0, minute=0, second=0, microsecond=0)
    ordered = sorted(windows)
    for day_offset in (0, 1):
        base_day = day_start + timedelta(days=day_offset)
        for start_hour, _ in ordered:
            candidate = base_day + timedelta(hours=start_hour)
            if candidate > bjt:
                return candidate
    # Unreachable for valid non-empty windows, fallback 24h later.
    return day_start + timedelta(days=1, hours=ordered[0][0])


def seconds_until_window_end(dt: datetime, windows: Sequence[tuple[int, int]]) -> float:
    """Return remaining seconds until the active window closes."""
    bjt = dt.astimezone(BJT)
    day_start = bjt.replace(hour=0, minute=0, second=0, microsecond=0)
    for start_hour, end_hour in sorted(windows):
        if start_hour <= bjt.hour < end_hour:
            window_end = day_start + timedelta(hours=end_hour)
            return max(0.0, (window_end - bjt).total_seconds())
    return 0.0


def sleep_interruptible(
    seconds: float,
    *,
    max_chunk: float = 60.0,
    clock: Callable[[], datetime] = now_bjt,
    sleep_fn: Callable[[float], None] = time.sleep,
    stop_event: threading.Event | None = None,
) -> bool:
    """Sleep up to `seconds` in short chunks; return False if stopped early."""
    if stop_event is not None and stop_event.is_set():
        return False
    if seconds <= 0:
        return True
    deadline = clock().astimezone(BJT) + timedelta(seconds=seconds)
    while True:
        if stop_event is not None and stop_event.is_set():
            return False
        remaining = (deadline - clock().astimezone(BJT)).total_seconds()
        if remaining <= 0:
            return True
        chunk = min(remaining, max_chunk)
        if stop_event is not None and sleep_fn is time.sleep:
            if stop_event.wait(chunk):
                return False
        else:
            sleep_fn(chunk)


def resolve_colab_bin(
    colab_bin: str, *, base_dir: str | None = None
) -> str | None:
    """Resolve `colab` executable via bundled `.venv`, explicit path, or PATH."""
    if os.path.sep in colab_bin or (os.path.altsep and os.path.altsep in colab_bin):
        if os.path.isfile(colab_bin):
            return os.path.abspath(colab_bin)
        return None

    if colab_bin == "colab":
        script_dir = base_dir or os.path.dirname(os.path.abspath(__file__))
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates = [
            os.path.join(script_dir, ".venv", "Scripts", "colab.exe"),
            os.path.join(script_dir, ".venv", "Scripts", "colab.cmd"),
            os.path.join(script_dir, ".venv", "Scripts", "colab"),
            os.path.join(script_dir, ".venv", "bin", "colab"),
            os.path.join(exe_dir, "colab.exe"),
            os.path.join(exe_dir, "colab"),
        ]
        for candidate in candidates:
            if os.path.isfile(candidate):
                return os.path.abspath(candidate)

    return shutil.which(colab_bin)


def build_colab_env(
    request_timeout: float | None = None,
    *,
    assign_retries: int = 0,
    retry_backoff: float | None = None,
) -> dict[str, str]:
    """Build subprocess environment with COLAB_CLI_ASSIGN_RETRIES and timeouts."""
    env = os.environ.copy()
    env["COLAB_CLI_ASSIGN_RETRIES"] = str(max(0, int(assign_retries)))
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    if request_timeout is not None:
        env["COLAB_CLI_REQUEST_TIMEOUT"] = str(request_timeout)
    if retry_backoff is not None:
        env["COLAB_CLI_RETRY_BACKOFF"] = str(retry_backoff)
    return env


def build_colab_cmd(
    colab_bin: str,
    subcommand_args: Sequence[str],
    global_opts: GlobalCliOptions | None = None,
) -> list[str]:
    """Build a `colab` CLI command with global flags placed before subcommands."""
    cmd = [colab_bin]
    if global_opts is not None:
        if global_opts.auth:
            cmd.extend(["--auth", global_opts.auth])
        if global_opts.config:
            cmd.extend(["--config", global_opts.config])
        if global_opts.public_api:
            cmd.append("--public-api")
    cmd.extend(subcommand_args)
    return cmd


def parse_sessions_output(stdout: str) -> list[SessionInfo]:
    """Parse active sessions printed by `colab sessions`."""
    sessions: list[SessionInfo] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = SESSION_LINE_RE.match(line)
        if not match:
            continue
        shape_match = SHAPE_RE.search(line)
        shape = shape_match.group(1).strip() if shape_match else ""
        sessions.append(
            SessionInfo(
                name=match.group("name").strip(),
                endpoint=match.group("endpoint").strip(),
                hardware=match.group("hardware").strip().upper(),
                raw_line=line,
                shape=shape,
            )
        )
    return sessions


def has_auth_error(text: str) -> bool:
    """Return True if CLI output suggests missing or expired authentication."""
    lowered = text.lower()
    return any(pattern in lowered for pattern in AUTH_ERROR_PATTERNS)


def has_retryable_error(text: str) -> bool:
    """Return True if failure output matches a transient/retryable error."""
    lowered = text.lower()
    return any(pattern in lowered for pattern in RETRYABLE_ERROR_PATTERNS)


def is_colab_update_banner_line(line: str) -> bool:
    """Return True if a single output line belongs to `colab_cli/auto_update.py` upgrade banner."""
    if not isinstance(line, str):
        return False
    stripped = _ANSI_ESCAPE_RE.sub("", line).strip()
    if not stripped:
        return False
    if stripped.startswith("[colab] A new version of Colab CLI is available:"):
        return True
    if stripped == "[colab] You can run 'colab update --install' to upgrade in place.":
        return True
    if _COLAB_UPDATE_RUN_LINE_RE.match(stripped):
        return True
    if stripped.startswith('[colab] To silence this check, set "enable_update_check": false'):
        return True
    return False


def strip_colab_update_banner(text: str) -> str:
    """Remove `colab-cli` upgrade banner lines and blank lines caused by them."""
    if not isinstance(text, str):
        return ""
    if not text:
        return ""
    lines = text.splitlines()
    banner_flags = [is_colab_update_banner_line(ln) for ln in lines]
    if not any(banner_flags):
        return text
    kept: list[str] = []
    idx = 0
    total = len(lines)
    while idx < total:
        if banner_flags[idx]:
            if kept and not kept[-1].strip():
                kept.pop()
            while idx < total and banner_flags[idx]:
                idx += 1
            if idx < total and not lines[idx].strip():
                idx += 1
            continue
        kept.append(lines[idx])
        idx += 1
    while kept and not kept[0].strip():
        kept.pop(0)
    while kept and not kept[-1].strip():
        kept.pop()
    return "\n".join(kept)


def _summarize_output(stdout: str, stderr: str) -> str:
    cleaned_parts = []
    for part in (stderr, stdout):
        if isinstance(part, str) and part.strip():
            cleaned = strip_colab_update_banner(part).strip()
            if cleaned:
                cleaned_parts.append(cleaned)
    combined = "\n".join(cleaned_parts)
    if not combined:
        return "无输出"
    lines = [line.strip() for line in combined.splitlines() if line.strip()]
    tail = " | ".join(lines[-3:])
    return tail[:300]


def _build_runner_kwargs(
    env: Mapping[str, str],
    timeout: float,
    runner: object,
) -> dict[str, object]:
    """Build common subprocess runner kwargs without passing creationflags to mocks."""
    kwargs: dict[str, object] = {
        "env": dict(env),
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    flags = _subprocess_creationflags(runner)
    if flags:
        kwargs["creationflags"] = flags
    return kwargs


def _exec_cli_command(
    cmd: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout: float,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a CLI subprocess via `run_subprocess_managed` (real) or mock `runner`."""
    if runner is subprocess.run:
        import colab_grab_guard as guard_mod

        return guard_mod.run_subprocess_managed(
            list(cmd),
            env=env,
            timeout=timeout,
            creationflags=_subprocess_creationflags(runner),
            max_output_chars=200_000,
            stop_event=stop_event,
        )
    return runner(cmd, **_build_runner_kwargs(env, timeout, runner))


def fetch_active_sessions(
    colab_bin: str,
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None = None,
    *,
    timeout: float = 30.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> tuple[bool, list[SessionInfo], str]:
    """Query active server sessions via `colab sessions`."""
    cmd = build_colab_cmd(colab_bin, ["sessions"], global_opts)
    try:
        proc = _exec_cli_command(
            cmd, env=env, timeout=timeout, runner=runner, stop_event=stop_event
        )
    except subprocess.TimeoutExpired:
        return False, [], f"查询现有会话超时 ({timeout:.0f}s)"
    except OSError as exc:
        return False, [], f"启动 colab sessions 失败: {exc}"

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    sessions = parse_sessions_output(stdout)
    combined = f"{stdout}\n{stderr}"

    if proc.returncode != 0:
        return False, [], f"colab sessions 退出码 {proc.returncode}: {_summarize_output(stdout, stderr)}"
    # google-colab-cli's `sync_sessions` catches SystemExit during auth when
    # local store is empty and prints "No active sessions found on server."
    if not sessions and has_auth_error(combined):
        return False, [], f"Colab 认证失败或未登录: {_summarize_output(stdout, stderr)}"

    return True, sessions, ""


def stop_session(
    colab_bin: str,
    session_target: str,
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None = None,
    *,
    timeout: float = 30.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> tuple[bool, str]:
    """Stop an active Colab session via `colab stop -s <session_target>`."""
    target = session_target.strip()
    if not target:
        return False, "会话标识不能为空"
    cmd = build_colab_cmd(colab_bin, ["stop", "-s", target], global_opts)
    try:
        proc = _exec_cli_command(
            cmd, env=env, timeout=timeout, runner=runner, stop_event=stop_event
        )
    except subprocess.TimeoutExpired:
        return False, f"停止会话超时 ({timeout:.0f}s)"
    except OSError as exc:
        return False, f"启动 colab stop 失败: {exc}"

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    summary = _summarize_output(stdout, stderr)
    if proc.returncode == 0:
        return True, summary
    return False, f"colab stop 退出码 {proc.returncode}: {summary}"


def fetch_usage_info(
    colab_bin: str,
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None = None,
    *,
    timeout: float = 30.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> tuple[bool, str]:
    """Query account compute-unit usage rate and balance via `colab usage`."""
    cmd = build_colab_cmd(colab_bin, ["usage"], global_opts)
    try:
        proc = _exec_cli_command(
            cmd, env=env, timeout=timeout, runner=runner, stop_event=stop_event
        )
    except subprocess.TimeoutExpired:
        return False, f"查询配额信息超时 ({timeout:.0f}s)"
    except OSError as exc:
        return False, f"启动 colab usage 失败: {exc}"

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    cleaned_stdout = strip_colab_update_banner(stdout).strip()
    if proc.returncode != 0:
        return False, f"colab usage 退出码 {proc.returncode}: {_summarize_output(stdout, stderr)}"
    combined = f"{cleaned_stdout}\n{strip_colab_update_banner(stderr)}"
    if not cleaned_stdout and has_auth_error(combined):
        return False, f"Colab 认证失败或未登录: {_summarize_output(stdout, stderr)}"
    return True, cleaned_stdout


def fetch_session_url(
    colab_bin: str,
    session_name: str | None,
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None = None,
    *,
    timeout: float = 10.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> str | None:
    """Best-effort fetch of the Colab web URL for an active local session."""
    if not session_name or session_name == "?":
        return None
    cmd = build_colab_cmd(colab_bin, ["url", "-s", session_name], global_opts)
    try:
        proc = _exec_cli_command(
            cmd, env=env, timeout=timeout, runner=runner, stop_event=stop_event
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    match = URL_RE.search(proc.stdout or "")
    return match.group(0) if match else None


def _append_authuser_query(url: str, authuser: str) -> str:
    clean_authuser = authuser.strip() if isinstance(authuser, str) else ""
    if not clean_authuser:
        return url
    if not clean_authuser.isascii() or not clean_authuser.isdigit():
        raise ValueError(
            f"Invalid --authuser {authuser!r}; must be a non-negative integer"
        )
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return url
    kept_params = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k != "authuser"
    ]
    kept_params.append(("authuser", clean_authuser))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(kept_params), parts.fragment)
    )


def build_connect_url(
    endpoint: str,
    *,
    notebook_url: str | None = None,
    authuser: str = "",
    host: str = DEFAULT_COLAB_HOST,
) -> str:
    """Build a Colab browser URL that attaches directly to an existing endpoint."""
    clean_endpoint = endpoint.strip("/")
    backend_path = f"/tun/m/{clean_endpoint}"
    dbu_value = quote(backend_path, safe="")
    clean_authuser = authuser.strip() if isinstance(authuser, str) else ""
    if clean_authuser and (not clean_authuser.isascii() or not clean_authuser.isdigit()):
        raise ValueError(
            f"Invalid --authuser {authuser!r}; must be a non-negative integer"
        )

    if notebook_url and notebook_url.strip():
        parts = urlsplit(notebook_url.strip())
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(
                f"Invalid --notebook-url {notebook_url!r}; must start with http:// or https://"
            )
        origin = f"{parts.scheme}://{parts.netloc}"
        kept_params = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k != "dbu" and not (clean_authuser and k == "authuser")
        ]
        if clean_authuser:
            kept_params.append(("authuser", clean_authuser))
        query = urlencode(kept_params)
        query = f"{query}&dbu={dbu_value}" if query else f"dbu={dbu_value}"
        path = parts.path or "/notebooks/empty.ipynb"
        fragment = f"datalabBackendUrl={origin}{backend_path}"
        return urlunsplit((parts.scheme, parts.netloc, path, query, fragment))

    host_clean = host.rstrip("/")
    auth_prefix = f"authuser={clean_authuser}&" if clean_authuser else ""
    return (
        f"{host_clean}/notebooks/empty.ipynb"
        f"?{auth_prefix}dbu={dbu_value}"
        f"#datalabBackendUrl={host_clean}{backend_path}"
    )


def resolve_connect_url(
    colab_bin: str,
    session_name: str | None,
    endpoint: str | None,
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None = None,
    *,
    notebook_url: str | None = None,
    colab_authuser: str = "",
    bindings_path: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> str | None:
    """Resolve the attachable Colab URL via native binding, `--notebook-url`, `colab url`, or endpoint."""
    if endpoint:
        try:
            import colab_session_binder as binder

            binding = binder.get_session_binding(endpoint, path=bindings_path)
        except Exception:
            binding = None
        if binding is not None:
            use_binding = True
            if notebook_url and notebook_url.strip():
                try:
                    req_target = binder.parse_colab_notebook_target(
                        notebook_url, authuser=colab_authuser
                    )
                    use_binding = bool(
                        req_target.file_id and req_target.file_id == binding.file_id
                    )
                except ValueError:
                    use_binding = False
            if use_binding:
                try:
                    return binder.build_bound_notebook_url(
                        binding.canonical_url, authuser=colab_authuser
                    )
                except Exception:
                    return binding.canonical_url

    if notebook_url and endpoint:
        return build_connect_url(
            endpoint, notebook_url=notebook_url, authuser=colab_authuser
        )
    url = fetch_session_url(
        colab_bin, session_name, env, global_opts, runner=runner, stop_event=stop_event
    )
    if url:
        return _append_authuser_query(url, colab_authuser)
    if endpoint:
        return build_connect_url(endpoint, authuser=colab_authuser)
    return None


def _binder_script_path() -> Path:
    return Path(__file__).resolve().parent / "colab_session_binder.py"


def _resolve_binder_python(colab_bin: str) -> str | None:
    """Return sibling Python interpreter path for real `colab.exe` / `colab` binaries."""
    if not colab_bin or not isinstance(colab_bin, str):
        return None
    resolved = resolve_colab_bin(colab_bin) or colab_bin
    _, ext = os.path.splitext(resolved)
    if ext.lower() in (".cmd", ".bat", ".ps1", ".py"):
        return None
    if os.path.sep not in resolved and (not os.path.altsep or os.path.altsep not in resolved):
        located = shutil.which(resolved)
        if not located:
            return None
        resolved = located
        if os.path.splitext(resolved)[1].lower() in (".cmd", ".bat", ".ps1", ".py"):
            return None

    try:
        parent = Path(resolved).resolve().parent
    except OSError:
        return None
    candidates = ("python.exe",) if sys.platform == "win32" else ("python3", "python")
    for name in candidates:
        candidate = parent / name
        if candidate.is_file():
            return str(candidate)
    return None


def _should_use_notebook_binder(
    colab_bin: str,
    global_opts: GlobalCliOptions | None,
    *,
    bind_notebook_session: bool,
    notebook_url: str | None,
    colab_authuser: str,
    runner: object,
) -> tuple[bool, str | None]:
    """Return `(True, python_exe)` when native notebook-bound allocation should run."""
    if not bind_notebook_session:
        return False, None
    if runner is not subprocess.run:
        return False, None
    if global_opts is not None and global_opts.public_api:
        return False, None
    py_bin = _resolve_binder_python(colab_bin)
    if py_bin is None:
        return False, None
    if not _binder_script_path().is_file():
        return False, None
    try:
        import colab_session_binder as binder

        target = binder.parse_colab_notebook_target(
            notebook_url, authuser=colab_authuser
        )
    except Exception:
        return False, None
    if target.nbh is None:
        return False, None
    return True, py_bin


def _parse_binder_json_output(stdout: str) -> dict[str, Any] | None:
    """Extract the structured JSON payload emitted by `colab_session_binder.py`."""
    marker = "__COLAB_BINDER_JSON__:"
    for raw_line in reversed(stdout.splitlines()):
        idx = raw_line.find(marker)
        if idx < 0:
            continue
        payload_text = raw_line[idx + len(marker) :].strip()
        try:
            parsed = json.loads(payload_text)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _make_session_name_if_prefixed(
    gpu: str,
    *,
    session_prefix: str | None,
    clock: Callable[[], datetime] = now_bjt,
) -> str | None:
    if not session_prefix:
        return None
    normalized = gpu.strip().upper()
    label = "cpu" if normalized == "CPU" else gpu.lower()
    stamp = clock().astimezone(BJT).strftime("%H%M%S")
    return f"{session_prefix}-{label}-{stamp}"


def _attempt_allocate_bound_gpu(
    binder_python: str,
    gpu: str,
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None,
    *,
    before_endpoints: set[str] | None = None,
    reuse_existing: bool = False,
    session_prefix: str | None = None,
    high_mem: bool = False,
    notebook_url: str | None = None,
    colab_authuser: str = "",
    subprocess_timeout: float = 150.0,
    clock: Callable[[], datetime] = now_bjt,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> tuple[bool, str | None, str, bool, dict[str, Any] | None]:
    """Allocate a runtime bound to the target notebook via `colab_session_binder.py`."""
    session_name = _make_session_name_if_prefixed(
        gpu, session_prefix=session_prefix, clock=clock
    )
    cmd: list[str] = [binder_python, str(_binder_script_path()), "--assign", "--gpu", gpu]
    if session_name:
        cmd.extend(["--session-name", session_name])
    if high_mem:
        cmd.append("--high-mem")
    if notebook_url and notebook_url.strip():
        cmd.extend(["--notebook-url", notebook_url.strip()])
    if colab_authuser and colab_authuser.strip():
        cmd.extend(["--authuser", colab_authuser.strip()])
    if global_opts is not None:
        if global_opts.auth:
            cmd.extend(["--auth", global_opts.auth])
        if global_opts.config:
            cmd.extend(["--config", global_opts.config])
    if before_endpoints:
        cmd.extend(["--before-endpoints", ",".join(sorted(before_endpoints))])
    if reuse_existing:
        cmd.append("--reuse-existing")

    try:
        proc = _exec_cli_command(
            cmd,
            env=env,
            timeout=subprocess_timeout,
            runner=runner,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired as exc:
        partial_out = exc.stdout if isinstance(exc.stdout, str) else ""
        name_match = CREATING_SESSION_RE.search(partial_out)
        resolved_name = name_match.group(1) if name_match else session_name
        return False, resolved_name, f"子进程超时 ({subprocess_timeout:.0f}s)", True, None
    except OSError as exc:
        return False, None, f"启动绑定分配进程失败: {exc}", False, None

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    binder_data = _parse_binder_json_output(stdout)
    name_match = CREATING_SESSION_RE.search(stdout)
    parsed_name = (
        str(binder_data.get("session_name"))
        if binder_data and binder_data.get("session_name")
        else (name_match.group(1) if name_match else session_name)
    )

    if proc.returncode == 0 and binder_data and binder_data.get("ok"):
        return True, parsed_name, "Session READY", False, binder_data

    err_detail = (
        str(binder_data.get("error"))
        if binder_data and binder_data.get("error")
        else _summarize_output(stdout, stderr)
    )
    combined_lower = f"{stdout}\n{stderr}\n{err_detail}".lower()
    timed_out = any(pattern in combined_lower for pattern in TIMEOUT_ERROR_PATTERNS)
    return (
        False,
        parsed_name,
        f"退出码 {proc.returncode}: {err_detail}",
        timed_out,
        binder_data,
    )


def _ensure_session_binding_for_open(
    colab_bin: str,
    endpoint: str,
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None = None,
    *,
    notebook_url: str | None = None,
    colab_authuser: str = "",
    bindings_path: Path | None = None,
    timeout: float = 20.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> dict[str, Any] | None:
    """Best-effort ensure `/api/sessions` is registered on `endpoint` before browser open."""
    if not endpoint or runner is not subprocess.run:
        return None
    py_bin = _resolve_binder_python(colab_bin)
    script_path = _binder_script_path()
    if py_bin is None or not script_path.is_file():
        return None

    cmd: list[str] = [
        py_bin,
        str(script_path),
        "--ensure-session",
        "--endpoint",
        endpoint,
    ]
    if notebook_url and notebook_url.strip():
        cmd.extend(["--notebook-url", notebook_url.strip()])
    if colab_authuser and colab_authuser.strip():
        cmd.extend(["--authuser", colab_authuser.strip()])
    if global_opts is not None:
        if global_opts.auth:
            cmd.extend(["--auth", global_opts.auth])
        if global_opts.config:
            cmd.extend(["--config", global_opts.config])
    if bindings_path is not None:
        cmd.extend(["--bindings-path", str(bindings_path)])

    try:
        proc = _exec_cli_command(
            cmd, env=env, timeout=timeout, runner=runner, stop_event=stop_event
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    parsed = _parse_binder_json_output(proc.stdout or "")
    return parsed if proc.returncode == 0 else None


def _build_new_subcommand(
    gpu: str,
    *,
    session_prefix: str | None = None,
    high_mem: bool = False,
    clock: Callable[[], datetime] = now_bjt,
) -> list[str]:
    normalized = gpu.strip().upper()
    if normalized == "CPU":
        args = ["new"]
        label = "cpu"
    else:
        flag = "--tpu" if normalized in SUPPORTED_TPUS else "--gpu"
        args = ["new", flag, gpu]
        label = gpu.lower()
    if session_prefix:
        stamp = clock().astimezone(BJT).strftime("%H%M%S")
        args.extend(["-s", f"{session_prefix}-{label}-{stamp}"])
    if high_mem:
        args.append("--high-mem")
    return args


def attempt_allocate_gpu(
    colab_bin: str,
    gpu: str,
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None = None,
    *,
    session_prefix: str | None = None,
    high_mem: bool = False,
    subprocess_timeout: float = 150.0,
    clock: Callable[[], datetime] = now_bjt,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> tuple[bool, str | None, str, bool]:
    """Attempt one GPU/TPU allocation via `colab new --gpu/--tpu <model>`."""
    sub_args = _build_new_subcommand(
        gpu,
        session_prefix=session_prefix,
        high_mem=high_mem,
        clock=clock,
    )
    cmd = build_colab_cmd(colab_bin, sub_args, global_opts)
    try:
        proc = _exec_cli_command(
            cmd,
            env=env,
            timeout=subprocess_timeout,
            runner=runner,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired as exc:
        partial_out = exc.stdout if isinstance(exc.stdout, str) else ""
        name_match = CREATING_SESSION_RE.search(partial_out)
        session_name = name_match.group(1) if name_match else None
        return False, session_name, f"子进程超时 ({subprocess_timeout:.0f}s)", True
    except OSError as exc:
        return False, None, f"启动 colab new 失败: {exc}", False

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    name_match = CREATING_SESSION_RE.search(stdout)
    session_name = name_match.group(1) if name_match else None
    summary = _summarize_output(stdout, stderr)

    if proc.returncode == 0:
        return True, session_name, summary, False

    lowered = f"{stdout}\n{stderr}".lower()
    timed_out = any(pattern in lowered for pattern in TIMEOUT_ERROR_PATTERNS)
    return False, session_name, f"退出码 {proc.returncode}: {summary}", timed_out


def _hardware_matches(actual: str, target: str) -> bool:
    """Return True if parsed session hardware matches target accelerator or CPU fallback."""
    actual_u = actual.strip().upper()
    target_u = target.strip().upper()
    if actual_u == target_u:
        return True
    if target_u == "CPU" and actual_u in ("CPU", "CPU-HIGH", "NONE"):
        return True
    return False


def _reconcile_after_success(
    colab_bin: str,
    gpu: str,
    session_name: str | None,
    before_endpoints: set[str],
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    stop_event: threading.Event | None = None,
) -> tuple[str, str | None]:
    """Find endpoint and refined session name after `colab new` succeeds."""
    ok, sessions, _ = fetch_active_sessions(
        colab_bin, env, global_opts, runner=runner, stop_event=stop_event
    )
    if ok:
        if session_name:
            for item in sessions:
                if item.name == session_name:
                    return item.name, item.endpoint
        for item in sessions:
            if item.endpoint not in before_endpoints and _hardware_matches(item.hardware, gpu):
                resolved_name = item.name if item.name != "?" else (session_name or item.endpoint)
                return resolved_name, item.endpoint
    return session_name or f"{gpu}-session", None


def _try_recover_allocated_session(
    colab_bin: str,
    gpu: str,
    session_name: str | None,
    before_endpoints: set[str],
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None,
    *,
    notebook_url: str | None,
    colab_authuser: str = "",
    bind_notebook_session: bool = False,
    clock: Callable[[], datetime],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    log_callback: Callable[[str, str], None] | None,
    failure_label: str,
    stop_event: threading.Event | None = None,
) -> GrabSuccess | None:
    """Re-query active sessions and return GrabSuccess if `gpu` appeared on the server."""
    rec_ok, rec_sessions, rec_err = fetch_active_sessions(
        colab_bin, env, global_opts, runner=runner, stop_event=stop_event
    )
    if not rec_ok:
        if stop_event is None or not stop_event.is_set():
            log(
                f"{failure_label}后核对会话失败：{rec_err}",
                clock=clock,
                level="ERROR",
                log_callback=log_callback,
            )
        return None
    for item in rec_sessions:
        if item.endpoint not in before_endpoints and _hardware_matches(item.hardware, gpu):
            resolved_name = (
                item.name
                if item.name != "?"
                else (session_name or item.endpoint)
            )
            bound_ok = False
            binding_note = ""
            if bind_notebook_session:
                ensured = _ensure_session_binding_for_open(
                    colab_bin,
                    item.endpoint,
                    env,
                    global_opts,
                    notebook_url=notebook_url,
                    colab_authuser=colab_authuser,
                    runner=runner,
                    stop_event=stop_event,
                )
                if ensured and ensured.get("ok"):
                    bound_ok = True
                    if ensured.get("session_registered"):
                        binding_note = "已绑定目标笔记本并注册运行时会话（打开即自动接入）"
                    else:
                        detail_text = ensured.get("session_register_detail", "")
                        binding_note = f"已绑定目标笔记本，但预注册会话未完成（{detail_text}）"
            url = resolve_connect_url(
                colab_bin,
                resolved_name,
                item.endpoint,
                env,
                global_opts,
                notebook_url=notebook_url,
                colab_authuser=colab_authuser,
                runner=runner,
                stop_event=stop_event,
            )
            return GrabSuccess(
                gpu=gpu,
                session_name=resolved_name,
                endpoint=item.endpoint,
                url=url,
                recovered_after_timeout=True,
                bound_notebook=bound_ok,
                binding_note=binding_note,
            )
    return None


def _sleep_reconcile_delay(
    delay_sec: float,
    *,
    clock: Callable[[], datetime],
    sleep_fn: Callable[[float], None],
    stop_event: threading.Event | None,
    log_callback: Callable[[str, str], None] | None,
) -> bool:
    """Wait `delay_sec` before reconciliation without spinning on fixed test clocks."""
    if delay_sec <= 0:
        return not (stop_event is not None and stop_event.is_set())
    if stop_event is not None and sleep_fn is time.sleep:
        # Use wall-clock now_bjt here because caller `clock` may be a fixed test clock.
        if not sleep_interruptible(
            delay_sec,
            clock=now_bjt,
            sleep_fn=sleep_fn,
            stop_event=stop_event,
        ):
            log(
                "收到停止信号，中止本轮剩余型号申请。",
                clock=clock,
                level="WARN",
                log_callback=log_callback,
            )
            return False
        return True
    if stop_event is not None and stop_event.is_set():
        log(
            "收到停止信号，中止本轮剩余型号申请。",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
        return False
    sleep_fn(delay_sec)
    if stop_event is not None and stop_event.is_set():
        log(
            "收到停止信号，中止本轮剩余型号申请。",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
        return False
    return True


def _finalize_guard_failure(
    err_kind: str,
    abort_round: bool,
    human_note: str,
    *,
    round_meta: dict[str, Any] | None,
    clock: Callable[[], datetime],
    log_callback: Callable[[str, str], None] | None,
) -> bool:
    """Record failure metadata/logs for `guard.record_failure` and return `abort_round`."""
    if round_meta is not None:
        kinds = round_meta.setdefault("failure_kinds", [])
        if isinstance(kinds, list):
            kinds.append(err_kind)
    if err_kind in (
        "rate_limit",
        "auth",
        "not_entitled",
        "too_many_sessions",
        "notebook_conflict",
    ):
        log(
            f"[防风控] {human_note}",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
    if abort_round:
        log(
            f"WARN: 检测到 {err_kind} 风险信号，立即中断本轮剩余型号申请以防止触发风控标记。",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
        if round_meta is not None:
            round_meta["aborted_kind"] = err_kind
            round_meta["had_rate_limit"] = err_kind == "rate_limit"
        return True
    return False


def _wait_inter_gpu_delay(
    guard: Any,
    inter_gpu_delay_sec: float,
    windows: Sequence[tuple[int, int]],
    *,
    clock: Callable[[], datetime],
    sleep_fn: Callable[[float], None],
    stop_event: threading.Event | None,
    log_callback: Callable[[str, str], None] | None,
    window_abort_msg: str,
) -> bool:
    """Sleep inter-GPU throttle delay if > 0 and verify we remain inside `windows`."""
    delay = (
        guard.next_inter_gpu_delay()
        if guard is not None
        else max(0.0, float(inter_gpu_delay_sec))
    )
    if delay <= 0.0:
        return True
    if not _sleep_reconcile_delay(
        delay,
        clock=clock,
        sleep_fn=sleep_fn,
        stop_event=stop_event,
        log_callback=log_callback,
    ):
        return False
    if not is_in_window(clock(), windows):
        log(window_abort_msg, clock=clock, level="WARN", log_callback=log_callback)
        return False
    return True


def _handle_allocation_failure(
    colab_bin: str,
    gpu: str,
    session_name: str | None,
    detail: str,
    timed_out: bool,
    use_binder: bool,
    before_endpoints: set[str],
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None,
    *,
    notebook_url: str | None,
    colab_authuser: str,
    reconcile_on_retryable_error: bool,
    reconcile_delay_sec: float,
    guard: Any,
    base_interval: float,
    round_meta: dict[str, Any] | None,
    clock: Callable[[], datetime],
    sleep_fn: Callable[[float], None],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    stop_event: threading.Event | None,
    log_callback: Callable[[str, str], None] | None,
) -> tuple[GrabSuccess | None, bool]:
    """Handle failed or timed-out allocation with optional reconciliation and guard classification."""
    if stop_event is not None and stop_event.is_set():
        log(
            "收到停止信号，中止本轮剩余型号申请。",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
        return None, True

    if timed_out:
        log(
            f"{gpu} 请求超时，正在核对服务端是否已分配：{detail}",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
        recovered = _try_recover_allocated_session(
            colab_bin,
            gpu,
            session_name,
            before_endpoints,
            env,
            global_opts,
            notebook_url=notebook_url,
            colab_authuser=colab_authuser,
            bind_notebook_session=use_binder,
            clock=clock,
            runner=runner,
            log_callback=log_callback,
            failure_label="超时",
            stop_event=stop_event,
        )
        if recovered is not None:
            if guard is not None:
                guard.record_success()
            return recovered, False
        if stop_event is not None and stop_event.is_set():
            log(
                "收到停止信号，中止本轮剩余型号申请。",
                clock=clock,
                level="WARN",
                log_callback=log_callback,
            )
            return None, True
        if guard is not None:
            err_kind, abort_round, human_note = guard.record_failure(
                gpu, detail, base_interval=base_interval
            )
            if _finalize_guard_failure(
                err_kind,
                abort_round,
                human_note,
                round_meta=round_meta,
                clock=clock,
                log_callback=log_callback,
            ):
                return None, True
        return None, False

    err_kind = ""
    abort_round = False
    human_note = ""
    if guard is not None:
        err_kind, abort_round, human_note = guard.record_failure(
            gpu, detail, base_interval=base_interval
        )
        allow_reconcile = err_kind in ("capacity", "other")
    else:
        allow_reconcile = True

    if allow_reconcile and reconcile_on_retryable_error and has_retryable_error(detail):
        log(
            f"{gpu} 遇到可重试错误（{detail}），等待 {reconcile_delay_sec:g} 秒后核对云端是否实际已分配...",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
        if not _sleep_reconcile_delay(
            reconcile_delay_sec,
            clock=clock,
            sleep_fn=sleep_fn,
            stop_event=stop_event,
            log_callback=log_callback,
        ):
            return None, True
        recovered = _try_recover_allocated_session(
            colab_bin,
            gpu,
            session_name,
            before_endpoints,
            env,
            global_opts,
            notebook_url=notebook_url,
            colab_authuser=colab_authuser,
            bind_notebook_session=use_binder,
            clock=clock,
            runner=runner,
            log_callback=log_callback,
            failure_label="可重试错误",
            stop_event=stop_event,
        )
        if recovered is not None:
            if guard is not None:
                guard.record_success()
            return recovered, False
        if stop_event is not None and stop_event.is_set():
            log(
                "收到停止信号，中止本轮剩余型号申请。",
                clock=clock,
                level="WARN",
                log_callback=log_callback,
            )
            return None, True

    log(f"{gpu} 申请未成功：{detail}", clock=clock, level="WARN", log_callback=log_callback)
    if guard is not None:
        if _finalize_guard_failure(
            err_kind,
            abort_round,
            human_note,
            round_meta=round_meta,
            clock=clock,
            log_callback=log_callback,
        ):
            return None, True
    return None, False


def _attempt_and_reconcile_target(
    colab_bin: str,
    gpu: str,
    before_endpoints: set[str],
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None,
    *,
    session_prefix: str | None,
    high_mem: bool,
    subprocess_timeout: float,
    notebook_url: str | None,
    bind_notebook_session: bool = True,
    colab_authuser: str = "",
    reuse_existing: bool = False,
    reconcile_on_retryable_error: bool,
    reconcile_delay_sec: float,
    guard: Any = None,
    base_interval: float = DEFAULT_INTERVAL,
    round_meta: dict[str, Any] | None = None,
    clock: Callable[[], datetime],
    sleep_fn: Callable[[float], None],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    stop_event: threading.Event | None,
    log_callback: Callable[[str, str], None] | None,
    status_callback: Callable[[dict[str, object]], None] | None,
) -> tuple[GrabSuccess | None, bool]:
    """Attempt allocation for one target (`gpu` or `'CPU'`) with optional reconciliation.

    Returns `(grab_result, stopped_or_aborted)`.
    """
    if guard is not None:
        dec = guard.check_budget()
        if not dec.allow:
            log(
                f"触发防风控预算/退避保护，中止本轮剩余型号：{dec.reason}",
                clock=clock,
                level="WARN",
                log_callback=log_callback,
            )
            if round_meta is not None:
                round_meta["budget_wait"] = dec.wait_seconds
            return None, True

    _emit_status(status_callback, {"state": "requesting", "current_gpu": gpu})
    if guard is not None:
        guard.record_attempt(gpu)

    use_binder, binder_python = _should_use_notebook_binder(
        colab_bin,
        global_opts,
        bind_notebook_session=bind_notebook_session,
        notebook_url=notebook_url,
        colab_authuser=colab_authuser,
        runner=runner,
    )
    if use_binder and binder_python is not None:
        try:
            import colab_session_binder as binder

            target_info = binder.parse_colab_notebook_target(
                notebook_url, authuser=colab_authuser
            )
            target_label = f"{target_info.source}:{target_info.file_id}"
        except Exception:
            target_label = "目标笔记本"
        log(
            f"正在申请 {gpu} 并绑定目标笔记本 ({target_label}, COLAB_CLI_ASSIGN_RETRIES={env.get('COLAB_CLI_ASSIGN_RETRIES', '0')})...",
            clock=clock,
            log_callback=log_callback,
        )
        succeeded, session_name, detail, timed_out, binder_data = _attempt_allocate_bound_gpu(
            binder_python,
            gpu,
            env,
            global_opts,
            before_endpoints=before_endpoints,
            reuse_existing=reuse_existing,
            session_prefix=session_prefix,
            high_mem=high_mem,
            notebook_url=notebook_url,
            colab_authuser=colab_authuser,
            subprocess_timeout=subprocess_timeout,
            clock=clock,
            runner=runner,
            stop_event=stop_event,
        )
        if succeeded and binder_data:
            if guard is not None:
                guard.record_success()
            resolved_name = str(binder_data.get("session_name") or session_name or f"{gpu}-session")
            endpoint = str(binder_data.get("endpoint") or "") or None
            canonical_url = str(binder_data.get("canonical_url") or "") or None
            if not canonical_url:
                canonical_url = resolve_connect_url(
                    colab_bin,
                    resolved_name,
                    endpoint,
                    env,
                    global_opts,
                    notebook_url=notebook_url,
                    colab_authuser=colab_authuser,
                    runner=runner,
                    stop_event=stop_event,
                )
            reg_ok = bool(binder_data.get("session_registered"))
            reg_detail = str(binder_data.get("session_register_detail") or "")
            if reg_ok:
                note = "已绑定目标笔记本并注册运行时会话（打开即自动接入）"
                log(
                    f"已绑定目标笔记本并注册运行时会话，浏览器打开链接后将自动接入该 {gpu}。",
                    clock=clock,
                    log_callback=log_callback,
                )
            else:
                note = f"已绑定目标笔记本哈希 (nbh)，但预注册运行时会话未完成（{reg_detail}）"
                log(
                    f"已绑定目标笔记本哈希 (nbh)，但预注册运行时会话未完成（{reg_detail}），打开后可点击「连接」接入。",
                    clock=clock,
                    level="WARN",
                    log_callback=log_callback,
                )
            return (
                GrabSuccess(
                    gpu=gpu,
                    session_name=resolved_name,
                    endpoint=endpoint,
                    url=canonical_url,
                    recovered_after_timeout=False,
                    bound_notebook=True,
                    binding_note=note,
                ),
                False,
            )
    else:
        log(
            f"正在申请 {gpu} (COLAB_CLI_ASSIGN_RETRIES={env.get('COLAB_CLI_ASSIGN_RETRIES', '0')})...",
            clock=clock,
            log_callback=log_callback,
        )
        succeeded, session_name, detail, timed_out = attempt_allocate_gpu(
            colab_bin,
            gpu,
            env,
            global_opts,
            session_prefix=session_prefix,
            high_mem=high_mem,
            subprocess_timeout=subprocess_timeout,
            clock=clock,
            runner=runner,
            stop_event=stop_event,
        )

        if succeeded:
            if guard is not None:
                guard.record_success()
            resolved_name, endpoint = _reconcile_after_success(
                colab_bin,
                gpu,
                session_name,
                before_endpoints,
                env,
                global_opts,
                runner,
                stop_event=stop_event,
            )
            url = resolve_connect_url(
                colab_bin,
                resolved_name,
                endpoint,
                env,
                global_opts,
                notebook_url=notebook_url,
                colab_authuser=colab_authuser,
                runner=runner,
                stop_event=stop_event,
            )
            return (
                GrabSuccess(
                    gpu=gpu,
                    session_name=resolved_name,
                    endpoint=endpoint,
                    url=url,
                    recovered_after_timeout=False,
                ),
                False,
            )

    return _handle_allocation_failure(
        colab_bin,
        gpu,
        session_name,
        detail,
        timed_out,
        use_binder,
        before_endpoints,
        env,
        global_opts,
        notebook_url=notebook_url,
        colab_authuser=colab_authuser,
        reconcile_on_retryable_error=reconcile_on_retryable_error,
        reconcile_delay_sec=reconcile_delay_sec,
        guard=guard,
        base_interval=base_interval,
        round_meta=round_meta,
        clock=clock,
        sleep_fn=sleep_fn,
        runner=runner,
        stop_event=stop_event,
        log_callback=log_callback,
    )


def run_one_round(
    colab_bin: str,
    gpus: Sequence[str],
    windows: Sequence[tuple[int, int]],
    *,
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None = None,
    session_prefix: str | None = None,
    high_mem: bool = False,
    subprocess_timeout: float = 150.0,
    notebook_url: str | None = None,
    bind_notebook_session: bool = True,
    colab_authuser: str = "",
    dry_run: bool = False,
    skip_occupied: bool = True,
    reuse_existing: bool = False,
    reconcile_on_retryable_error: bool = False,
    reconcile_delay_sec: float = 3.0,
    allow_cpu_fallback: bool = False,
    guard: Any = None,
    inter_gpu_delay_sec: float = 0.0,
    round_meta: dict[str, Any] | None = None,
    base_interval: float = DEFAULT_INTERVAL,
    clock: Callable[[], datetime] = now_bjt,
    sleep_fn: Callable[[float], None] = time.sleep,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
    log_callback: Callable[[str, str], None] | None = None,
    status_callback: Callable[[dict[str, object]], None] | None = None,
) -> GrabSuccess | None:
    """Execute one polling round across `gpus` in priority order."""
    if stop_event is not None and stop_event.is_set():
        return None

    if guard is not None:
        if not reuse_existing and not dry_run and not allow_cpu_fallback:
            ready_gpus, cooled_gpus = guard.filter_ready_gpus(gpus)
            if not ready_gpus and cooled_gpus:
                cooled_desc = ", ".join(f"{g}({rem:.0f}s)" for g, rem in cooled_gpus)
                log(
                    f"所有目标型号均在冷却中，跳过本轮检测：{cooled_desc}",
                    clock=clock,
                    log_callback=log_callback,
                )
                if round_meta is not None:
                    round_meta["all_cooled_down"] = True
                return None
        if not dry_run:
            dec = guard.check_budget()
            if not dec.allow:
                log(
                    f"触发防风控预算/退避保护，跳过本轮：{dec.reason}",
                    clock=clock,
                    level="WARN",
                    log_callback=log_callback,
                )
                if round_meta is not None:
                    round_meta["budget_wait"] = dec.wait_seconds
                return None

    ok, sessions, err = fetch_active_sessions(
        colab_bin, env, global_opts, runner=runner, stop_event=stop_event
    )
    if stop_event is not None and stop_event.is_set():
        log("收到停止信号，中止本轮查询。", clock=clock, level="WARN", log_callback=log_callback)
        return None
    if not ok:
        log(f"跳过本轮：{err}", clock=clock, level="ERROR", log_callback=log_callback)
        if guard is not None:
            import colab_grab_guard as guard_mod

            if has_auth_error(err) or guard_mod.classify_assign_error(err) in ("auth", "rate_limit"):
                err_kind, abort_round, human_note = guard.record_failure(
                    "SESSION", err, base_interval=base_interval
                )
                _finalize_guard_failure(
                    err_kind,
                    abort_round,
                    human_note,
                    round_meta=round_meta,
                    clock=clock,
                    log_callback=log_callback,
                )
        return None

    _emit_status(status_callback, {"state": "sessions_updated", "sessions": sessions})

    occupied = {s.hardware for s in sessions}
    before_endpoints = {s.endpoint for s in sessions}
    if runner is subprocess.run:
        try:
            import colab_session_binder as binder

            binder.prune_session_bindings(before_endpoints)
        except Exception:
            pass

    if skip_occupied:
        skipped = [g for g in gpus if g in occupied]
        candidates = [g for g in gpus if g not in occupied]
    else:
        skipped = []
        candidates = list(gpus)

    if round_meta is not None:
        round_meta["unoccupied_candidates"] = list(candidates)
        round_meta["had_occupied_targets"] = bool(skipped)

    if sessions:
        active_desc = ", ".join(f"{s.hardware}({s.name}:{s.endpoint})" for s in sessions)
        log(f"当前已占用会话：{active_desc}", clock=clock, log_callback=log_callback)
    else:
        log("当前无活跃 Colab 会话。", clock=clock, log_callback=log_callback)

    if reuse_existing and sessions:
        for gpu in gpus:
            target_hw = gpu.strip().upper()
            matched = next((s for s in sessions if s.hardware == target_hw), None)
            if matched is None:
                continue
            resolved_name = matched.name if matched.name != "?" else matched.endpoint
            if dry_run:
                log(
                    f"[DRY-RUN] 检测到已有活跃 {matched.hardware} 会话 ({resolved_name}:{matched.endpoint})，开启复用后将直接连接而不发起 colab new。",
                    clock=clock,
                    log_callback=log_callback,
                )
                return None
            url_session_arg = None if matched.name == "?" else matched.name
            is_bound_reused = False
            try:
                import colab_session_binder as binder

                existing_binding = binder.get_session_binding(matched.endpoint)
                if existing_binding is not None:
                    _ensure_session_binding_for_open(
                        colab_bin,
                        matched.endpoint,
                        env,
                        global_opts,
                        notebook_url=notebook_url,
                        colab_authuser=colab_authuser,
                        runner=runner,
                        stop_event=stop_event,
                    )
                    is_bound_reused = True
            except Exception:
                pass
            url = resolve_connect_url(
                colab_bin,
                url_session_arg,
                matched.endpoint,
                env,
                global_opts,
                notebook_url=notebook_url,
                colab_authuser=colab_authuser,
                runner=runner,
                stop_event=stop_event,
            )
            log(
                f"检测到已有活跃 {matched.hardware} 会话 ({resolved_name}:{matched.endpoint})，直接复用。",
                clock=clock,
                log_callback=log_callback,
            )
            if guard is not None:
                guard.record_success()
            return GrabSuccess(
                gpu=matched.hardware,
                session_name=resolved_name,
                endpoint=matched.endpoint,
                url=url,
                recovered_after_timeout=False,
                reused_existing=True,
                bound_notebook=is_bound_reused,
                binding_note=(
                    "已绑定目标笔记本会话（打开即自动接入）" if is_bound_reused else ""
                ),
            )

    if skipped:
        log(f"跳过已占型号：{', '.join(skipped)}", clock=clock, log_callback=log_callback)

    if not candidates:
        if round_meta is not None:
            round_meta["all_occupied"] = True
        log("目标型号已全部被占用，本轮不发起申请。", clock=clock, log_callback=log_callback)
        return None

    if dry_run:
        planned = []
        for gpu in candidates:
            sub_args = _build_new_subcommand(
                gpu,
                session_prefix=session_prefix,
                high_mem=high_mem,
                clock=clock,
            )
            planned.append(" ".join(build_colab_cmd(colab_bin, sub_args, global_opts)))
        retries_val = env.get("COLAB_CLI_ASSIGN_RETRIES", "0")
        log(
            f"[DRY-RUN] 本轮将按顺序执行 (COLAB_CLI_ASSIGN_RETRIES={retries_val}): "
            + " ; ".join(planned),
            clock=clock,
            log_callback=log_callback,
        )
        if bind_notebook_session:
            try:
                import colab_session_binder as binder

                target_info = binder.parse_colab_notebook_target(
                    notebook_url, authuser=colab_authuser
                )
                if target_info.nbh and target_info.file_id:
                    log(
                        f"[DRY-RUN] [绑定笔记本] fileId={target_info.file_id} | "
                        f"nbh={target_info.nbh[:12]}... | 打开链接={target_info.canonical_url}",
                        clock=clock,
                        log_callback=log_callback,
                    )
            except Exception:
                pass
        if allow_cpu_fallback and (("CPU" not in occupied) or (not skip_occupied)):
            cpu_sub = _build_new_subcommand(
                "CPU",
                session_prefix=session_prefix,
                high_mem=high_mem,
                clock=clock,
            )
            cpu_cmd = " ".join(build_colab_cmd(colab_bin, cpu_sub, global_opts))
            log(
                f"[DRY-RUN] 若目标型号均失败，将保底尝试 CPU: {cpu_cmd}",
                clock=clock,
                log_callback=log_callback,
            )
        return None

    if guard is not None:
        ready_candidates, cooled_candidates = guard.filter_ready_gpus(candidates)
        if cooled_candidates:
            cooled_desc = ", ".join(f"{g}({rem:.0f}s)" for g, rem in cooled_candidates)
            log(
                f"跳过冷却中型号：{cooled_desc}",
                clock=clock,
                log_callback=log_callback,
            )
        candidates = ready_candidates
        if not candidates:
            if round_meta is not None:
                round_meta["all_cooled_down"] = True
            if not allow_cpu_fallback:
                log(
                    "剩余目标型号均在冷却中，本轮不发起申请。",
                    clock=clock,
                    log_callback=log_callback,
                )
                return None
            log(
                "目标型号均已占用或处于冷却中，跳过 GPU/TPU 申请。",
                clock=clock,
                log_callback=log_callback,
            )

    if candidates:
        log(f"本轮待申请顺序：{' -> '.join(candidates)}", clock=clock, log_callback=log_callback)

    for idx, gpu in enumerate(candidates):
        if stop_event is not None and stop_event.is_set():
            log("收到停止信号，中止本轮剩余型号申请。", clock=clock, level="WARN", log_callback=log_callback)
            return None
        if not is_in_window(clock(), windows):
            log("北京时间已超出运行窗口，中止本轮剩余型号申请。", clock=clock, level="WARN", log_callback=log_callback)
            return None

        if idx > 0:
            if guard is not None:
                dec = guard.check_budget()
                if not dec.allow:
                    log(
                        f"触发防风控预算/退避保护，中止本轮剩余型号：{dec.reason}",
                        clock=clock,
                        level="WARN",
                        log_callback=log_callback,
                    )
                    if round_meta is not None:
                        round_meta["budget_wait"] = dec.wait_seconds
                    return None
            if not _wait_inter_gpu_delay(
                guard,
                inter_gpu_delay_sec,
                windows,
                clock=clock,
                sleep_fn=sleep_fn,
                stop_event=stop_event,
                log_callback=log_callback,
                window_abort_msg="北京时间已超出运行窗口，中止本轮剩余型号申请。",
            ):
                return None

        result, stopped_or_aborted = _attempt_and_reconcile_target(
            colab_bin,
            gpu,
            before_endpoints,
            env,
            global_opts,
            session_prefix=session_prefix,
            high_mem=high_mem,
            subprocess_timeout=subprocess_timeout,
            notebook_url=notebook_url,
            bind_notebook_session=bind_notebook_session,
            colab_authuser=colab_authuser,
            reuse_existing=reuse_existing,
            reconcile_on_retryable_error=reconcile_on_retryable_error,
            reconcile_delay_sec=reconcile_delay_sec,
            guard=guard,
            base_interval=base_interval,
            round_meta=round_meta,
            clock=clock,
            sleep_fn=sleep_fn,
            runner=runner,
            stop_event=stop_event,
            log_callback=log_callback,
            status_callback=status_callback,
        )
        if result is not None:
            return result
        if stopped_or_aborted:
            return None

    if allow_cpu_fallback:
        if stop_event is not None and stop_event.is_set():
            log("收到停止信号，中止 CPU 保底申请。", clock=clock, level="WARN", log_callback=log_callback)
            return None
        if not is_in_window(clock(), windows):
            log("北京时间已超出运行窗口，中止 CPU 保底申请。", clock=clock, level="WARN", log_callback=log_callback)
            return None
        if ("CPU" not in occupied) or (not skip_occupied):
            if guard is not None:
                cpu_cooled, cpu_rem = guard.is_gpu_cooled_down("CPU")
                if cpu_cooled:
                    log(
                        f"跳过冷却中型号：CPU({cpu_rem:.0f}s)",
                        clock=clock,
                        log_callback=log_callback,
                    )
                    if round_meta is not None and not candidates:
                        round_meta["all_cooled_down"] = True
                    return None
            if candidates:
                if guard is not None:
                    dec = guard.check_budget()
                    if not dec.allow:
                        log(
                            f"触发防风控预算/退避保护，中止 CPU 保底申请：{dec.reason}",
                            clock=clock,
                            level="WARN",
                            log_callback=log_callback,
                        )
                        if round_meta is not None:
                            round_meta["budget_wait"] = dec.wait_seconds
                        return None
                if not _wait_inter_gpu_delay(
                    guard,
                    inter_gpu_delay_sec,
                    windows,
                    clock=clock,
                    sleep_fn=sleep_fn,
                    stop_event=stop_event,
                    log_callback=log_callback,
                    window_abort_msg="北京时间已超出运行窗口，中止 CPU 保底申请。",
                ):
                    return None
            log("目标 GPU/TPU 本轮均未分配成功，尝试 CPU 保底申请...", clock=clock, level="WARN", log_callback=log_callback)
            cpu_result, _ = _attempt_and_reconcile_target(
                colab_bin,
                "CPU",
                before_endpoints,
                env,
                global_opts,
                session_prefix=session_prefix,
                high_mem=high_mem,
                subprocess_timeout=subprocess_timeout,
                notebook_url=notebook_url,
                bind_notebook_session=bind_notebook_session,
                colab_authuser=colab_authuser,
                reuse_existing=reuse_existing,
                reconcile_on_retryable_error=reconcile_on_retryable_error,
                reconcile_delay_sec=reconcile_delay_sec,
                guard=guard,
                base_interval=base_interval,
                round_meta=round_meta,
                clock=clock,
                sleep_fn=sleep_fn,
                runner=runner,
                stop_event=stop_event,
                log_callback=log_callback,
                status_callback=status_callback,
            )
            if cpu_result is not None:
                return cpu_result

    return None


def _detect_webhook_provider(webhook_url: str) -> str:
    lower = webhook_url.lower()
    if "ntfy.sh" in lower:
        return "ntfy"
    if "open.feishu.cn" in lower or "open.larksuite.com" in lower:
        return "feishu"
    if "oapi.dingtalk.com" in lower:
        return "dingtalk"
    if "qyapi.weixin.qq.com" in lower:
        return "wecom"
    if "discord.com/api/webhooks" in lower or "discordapp.com/api/webhooks" in lower:
        return "discord"
    if "api.day.app" in lower:
        return "bark"
    if "api.telegram.org" in lower:
        return "telegram"
    return "generic"


def build_webhook_payload(
    webhook_url: str,
    title: str,
    body: str,
    *,
    provider: str = "auto",
    telegram_chat_id: str | None = None,
    click_url: str | None = None,
) -> tuple[bytes, dict[str, str]]:
    """Build HTTP payload and headers matching common webhook providers."""
    resolved = (provider or "auto").strip().lower()
    if resolved not in WEBHOOK_PROVIDERS:
        raise ValueError(f"Unsupported webhook provider {provider!r}")
    if resolved == "auto":
        resolved = _detect_webhook_provider(webhook_url)

    text = f"{title}\n{body}"

    if resolved == "ntfy":
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "Title": title.encode("ascii", "ignore").decode("ascii") or "Colab GPU Grabbed",
        }
        clean_click = (click_url or "").strip()
        if clean_click and "\r" not in clean_click and "\n" not in clean_click:
            try:
                clean_click.encode("latin-1")
            except UnicodeEncodeError:
                pass
            else:
                headers["Click"] = clean_click
        return text.encode("utf-8"), headers

    if resolved == "feishu":
        data: object = {"msg_type": "text", "content": {"text": text}}
    elif resolved in ("dingtalk", "wecom"):
        data = {"msgtype": "text", "text": {"content": text}}
    elif resolved == "discord":
        data = {"content": f"**{title}**\n{body}"}
    elif resolved == "bark":
        bark_data: dict[str, str] = {"title": title, "body": body}
        clean_click = (click_url or "").strip()
        if clean_click:
            bark_data["url"] = clean_click
        data = bark_data
    elif resolved == "telegram":
        chat_id = (telegram_chat_id or "").strip()
        if not chat_id:
            raise ValueError("Telegram 推送需要提供 Chat ID")
        data = {"chat_id": chat_id, "text": text}
    else:
        data = {"title": title, "body": body, "message": text, "text": text}

    return (
        json.dumps(data, ensure_ascii=False).encode("utf-8"),
        {"Content-Type": "application/json; charset=utf-8"},
    )


def send_desktop_notification(title: str, body: str) -> None:
    """Show an OS-native desktop notification (best-effort)."""
    if sys.platform == "win32":
        env = os.environ.copy()
        env["COLAB_NOTIFY_TITLE"] = title
        env["COLAB_NOTIFY_BODY"] = body
        win_kwargs: dict[str, object] = {
            "env": env,
            "stdin": subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "timeout": 15,
            "check": False,
        }
        flags = _subprocess_creationflags(subprocess.run)
        if flags:
            win_kwargs["creationflags"] = flags
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                _WINDOWS_NOTIFY_PS,
            ],
            **win_kwargs,
        )
        return

    if sys.platform == "darwin":
        subprocess.run(
            [
                "osascript",
                "-e",
                "on run argv\n"
                "display notification (item 2 of argv) with title (item 1 of argv) sound name \"Glass\"\n"
                "end run",
                title,
                body,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return

    notify_send = shutil.which("notify-send")
    if notify_send:
        subprocess.run(
            [notify_send, title, body],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )


def play_alert_sound(*, mode: str = "chime") -> None:
    """Emit terminal bell and Windows alert tones (best-effort)."""
    if sys.stdout is not None:
        try:
            sys.stdout.write("\a")
            sys.stdout.flush()
        except OSError:
            pass

    if winsound is not None:
        normalized = (mode or "chime").strip().lower()
        try:
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            if normalized == "beep":
                tones: tuple[tuple[int, int], ...] = ((1046, 180),)
            elif normalized == "urgent":
                tones = ((880, 160), (1046, 160), (1318, 260)) * 2
            else:
                tones = ((880, 160), (1046, 160), (1318, 260))
            for freq, duration_ms in tones:
                winsound.Beep(freq, duration_ms)
        except RuntimeError:
            pass


def copy_to_clipboard(text: str) -> bool:
    """Copy text to the OS clipboard (best-effort, never raises)."""
    if not isinstance(text, str):
        return False

    if sys.platform == "win32":
        flags = _subprocess_creationflags(subprocess.run)
        win_kwargs: dict[str, object] = {
            "capture_output": True,
            "timeout": 10,
            "check": False,
        }
        if flags:
            win_kwargs["creationflags"] = flags
        try:
            if text.isascii():
                proc = subprocess.run(
                    ["clip.exe"],
                    input=text,
                    text=True,
                    encoding="ascii",
                    **win_kwargs,
                )
            else:
                env = os.environ.copy()
                env["COLAB_CLIP_TEXT"] = text
                proc = subprocess.run(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-NonInteractive",
                        "-Command",
                        "Set-Clipboard -Value $env:COLAB_CLIP_TEXT",
                    ],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    text=True,
                    **win_kwargs,
                )
            return proc.returncode == 0
        except Exception:
            return False

    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["pbcopy"],
                input=text,
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=10,
                check=False,
            )
            return proc.returncode == 0
        except Exception:
            return False

    for cmd in (
        ["xclip", "-selection", "clipboard"],
        ["xsel", "--clipboard", "--input"],
    ):
        exe = shutil.which(cmd[0])
        if not exe:
            continue
        try:
            proc = subprocess.run(
                [exe, *cmd[1:]],
                input=text,
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0:
                return True
        except Exception:
            continue
    return False


def _format_result_template(
    template: str | None,
    default_template: str,
    result: GrabSuccess,
    *,
    clock: Callable[[], datetime] = now_bjt,
) -> str:
    """Format a GrabSuccess message template with safe fallback."""
    now_str = _format_bjt(clock())
    fallback = default_template.format(
        gpu=result.gpu,
        session=result.session_name,
        endpoint=result.endpoint or "",
        time=now_str,
    )
    tpl = (template or "").strip()
    if not tpl:
        return fallback
    try:
        formatted = tpl.format(
            gpu=result.gpu,
            session=result.session_name,
            endpoint=result.endpoint or "",
            time=now_str,
        ).strip()
        return formatted or fallback
    except Exception:
        return fallback


def format_notify_title(
    template: str | None,
    result: GrabSuccess,
    *,
    clock: Callable[[], datetime] = now_bjt,
) -> str:
    """Format notification title from template with safe fallback."""
    return _format_result_template(
        template, DEFAULT_NOTIFY_TITLE_TEMPLATE, result, clock=clock
    )


def format_voice_text(
    template: str | None,
    result: GrabSuccess,
    *,
    clock: Callable[[], datetime] = now_bjt,
) -> str:
    """Format TTS voice announcement text from template with safe fallback."""
    return _format_result_template(
        template, DEFAULT_VOICE_TEXT_TEMPLATE, result, clock=clock
    )


def send_voice_notification(text: str) -> None:
    """Speak notification text via Windows System.Speech TTS or macOS `say`."""
    clean = text.strip() if isinstance(text, str) else ""
    if not clean:
        return

    if sys.platform == "win32":
        env = os.environ.copy()
        env["COLAB_VOICE_TEXT"] = clean
        win_kwargs: dict[str, object] = {
            "env": env,
            "stdin": subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "timeout": 15,
            "check": False,
        }
        flags = _subprocess_creationflags(subprocess.run)
        if flags:
            win_kwargs["creationflags"] = flags
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                _WINDOWS_VOICE_PS,
            ],
            **win_kwargs,
        )
        return

    if sys.platform == "darwin":
        say_exe = shutil.which("say")
        if say_exe:
            subprocess.run(
                [say_exe, clean],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )


_COMMON_WEBHOOK_ROUTE_SEGMENTS = frozenset(
    {
        "api",
        "webhooks",
        "webhook",
        "cgi-bin",
        "open-apis",
        "bot",
        "v2",
        "hook",
        "robot",
        "send",
        "sendmessage",
    }
)


def _redact_webhook_url(url: str) -> str:
    """Redact credentials, path tokens, and query secrets from a webhook URL."""
    if not isinstance(url, str) or not url.strip():
        return "<REDACTED>"
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return "<REDACTED>"
    if parts.scheme and parts.netloc:
        host = parts.hostname or parts.netloc.split("@")[-1]
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        try:
            port_val = parts.port
        except ValueError:
            port_val = None
        port = f":{port_val}" if port_val is not None else ""
        return f"{parts.scheme}://{host}{port}/<REDACTED>"
    return "<REDACTED>"


def _sanitize_webhook_error(exc: BaseException, webhook_url: str) -> str:
    """Remove webhook URL and embedded token/key fragments from exception text."""
    text = str(exc) or type(exc).__name__
    raw_url = webhook_url.strip() if isinstance(webhook_url, str) else ""
    if not raw_url:
        return text

    redacted = _redact_webhook_url(raw_url)
    candidates: list[tuple[str, str]] = [(raw_url, redacted)]
    parts = urlsplit(raw_url)
    if parts.scheme and parts.netloc and parts.path:
        candidates.append((f"{parts.scheme}://{parts.netloc}{parts.path}", redacted))
    if parts.query:
        full_pq = f"{parts.path}?{parts.query}" if parts.path else f"?{parts.query}"
        candidates.append((full_pq, "/<REDACTED>"))
        candidates.append((parts.query, "<REDACTED>"))
        for _, val in parse_qsl(parts.query, keep_blank_values=True):
            if val and len(val) >= 4:
                candidates.append((val, "<REDACTED>"))
    if parts.password:
        candidates.append((parts.password, "<REDACTED>"))
    if parts.username:
        candidates.append((parts.username, "<REDACTED>"))
    if parts.path and parts.path != "/":
        candidates.append((parts.path, "/<REDACTED>"))
        for seg in parts.path.split("/"):
            clean_seg = seg.strip()
            if not clean_seg:
                continue
            if clean_seg.lower() in _COMMON_WEBHOOK_ROUTE_SEGMENTS:
                continue
            if len(clean_seg) >= 6 or ":" in clean_seg:
                candidates.append((clean_seg, "<REDACTED>"))

    # Replace longest secrets first so partial overlaps cannot leak suffixes.
    candidates.sort(key=lambda item: len(item[0]), reverse=True)
    for secret, replacement in candidates:
        if secret and secret in text:
            text = text.replace(secret, replacement)
    return text


def send_webhook(
    webhook_url: str,
    title: str,
    body: str,
    *,
    provider: str = "auto",
    telegram_chat_id: str | None = None,
    click_url: str | None = None,
) -> None:
    """POST notification payload to a configured webhook URL."""
    payload, headers = build_webhook_payload(
        webhook_url,
        title,
        body,
        provider=provider,
        telegram_chat_id=telegram_chat_id,
        click_url=click_url,
    )
    req = urllib.request.Request(
        webhook_url, data=payload, headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


def run_notify_command(cmd: str, result: GrabSuccess, title: str, body: str) -> None:
    """Invoke user-supplied notification shell command with result env vars."""
    env = os.environ.copy()
    env["COLAB_GRAB_GPU"] = result.gpu
    env["COLAB_GRAB_SESSION"] = result.session_name
    env["COLAB_GRAB_ENDPOINT"] = result.endpoint or ""
    env["COLAB_GRAB_URL"] = result.url or ""
    env["COLAB_GRAB_TITLE"] = title
    env["COLAB_GRAB_MESSAGE"] = body
    kwargs: dict[str, object] = {
        "shell": True,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "timeout": 15,
        "check": False,
    }
    if sys.platform == "win32" and (sys.stdout is None or sys.stderr is None):
        flags = _subprocess_creationflags(subprocess.run)
        if flags:
            kwargs["creationflags"] = flags
        kwargs["stdout"] = subprocess.DEVNULL
        kwargs["stderr"] = subprocess.DEVNULL
    subprocess.run(cmd, **kwargs)


def open_session_in_browser(
    url: str,
    *,
    opener: Callable[..., bool] = webbrowser.open,
    clock: Callable[[], datetime] = now_bjt,
    log_callback: Callable[[str, str], None] | None = None,
) -> bool:
    """Open the grabbed Colab attach URL in the system default browser."""
    try:
        opened = opener(url, new=2)
    except Exception as exc:
        log(
            f"自动打开浏览器失败（请手动复制上方 Colab URL）：{exc}",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
        return False
    if opened:
        log(f"已在浏览器中自动打开会话链接：{url}", clock=clock, log_callback=log_callback)
        return True
    log(
        f"已请求浏览器打开会话链接（如未弹出请手动访问）：{url}",
        clock=clock,
        log_callback=log_callback,
    )
    return False


def select_session_to_open(
    sessions: Sequence[SessionInfo],
    target: str,
    gpus: Sequence[str],
) -> SessionInfo | None:
    """Select an active session by 'auto' priority, name, endpoint, or GPU model."""
    if not sessions:
        return None
    clean = target.strip()
    if clean.lower() == "auto":
        for gpu in gpus:
            for item in sessions:
                if item.hardware == gpu:
                    return item
        return sessions[0]

    for item in sessions:
        if item.name == clean or item.endpoint == clean:
            return item

    wanted_gpu = clean.upper()
    for item in sessions:
        if item.hardware == wanted_gpu:
            return item
    return None


def open_existing_session(
    *,
    target: str,
    gpus: Sequence[str],
    colab_bin: str = "colab",
    global_opts: GlobalCliOptions | None = None,
    notebook_url: str | None = None,
    colab_authuser: str = "",
    bindings_path: Path | None = None,
    open_browser: bool = True,
    clock: Callable[[], datetime] = now_bjt,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    browser_opener: Callable[..., bool] = webbrowser.open,
) -> int:
    """Resolve an active Colab session attach URL and optionally open it."""
    resolved_bin = resolve_colab_bin(colab_bin)
    if resolved_bin is None:
        log(f"未找到可执行文件 '{colab_bin}'。", clock=clock)
        return 1

    env = build_colab_env()
    ok, sessions, err = fetch_active_sessions(
        resolved_bin, env, global_opts, runner=runner
    )
    if not ok:
        log(f"查询现有会话失败：{err}", clock=clock)
        return 1

    if not sessions:
        log("当前没有活跃的 Colab 会话。", clock=clock)
        return 1

    selected = select_session_to_open(sessions, target, gpus)
    if selected is None:
        avail = ", ".join(f"{s.hardware}({s.name}:{s.endpoint})" for s in sessions)
        log(f"未找到匹配的会话 {target!r}；当前活跃会话：{avail}", clock=clock)
        return 1

    binding = None
    try:
        import colab_session_binder as binder

        binding = binder.get_session_binding(selected.endpoint, path=bindings_path)
    except Exception:
        binding = None

    if binding is not None:
        _ensure_session_binding_for_open(
            resolved_bin,
            selected.endpoint,
            env,
            global_opts,
            notebook_url=notebook_url,
            colab_authuser=colab_authuser,
            bindings_path=bindings_path,
            runner=runner,
        )
    else:
        log(
            f"提示：会话 {selected.name} ({selected.endpoint}) 创建时未绑定笔记本 nbh，"
            "Colab 网页端可能无法通过 URL 参数自动切换并显示「未知笔记本 / 已断开」；"
            "新抢到的会话在开启笔记本绑定后可打开即自动接入。",
            clock=clock,
            level="WARN",
        )

    url = resolve_connect_url(
        resolved_bin,
        selected.name,
        selected.endpoint,
        env,
        global_opts,
        notebook_url=notebook_url,
        colab_authuser=colab_authuser,
        bindings_path=bindings_path,
        runner=runner,
    )
    if not url:
        log(f"无法生成会话 {selected.name} 的连接链接。", clock=clock)
        return 1

    if sys.stdout is not None:
        try:
            mode_label = (
                "已绑定笔记本（打开即自动接入）"
                if binding is not None
                else "未绑定（兼容旧版 URL 附着）"
            )
            print(
                f"会话: {selected.name} | 型号: {selected.hardware} | Endpoint: {selected.endpoint}\n"
                f"绑定状态: {mode_label}\n"
                f"Colab URL: {url}",
                flush=True,
            )
        except OSError:
            pass
    if open_browser:
        open_session_in_browser(url, opener=browser_opener, clock=clock)
    return 0


def export_ssh_config_cli(
    *,
    session_target: str = "",
    forward_ports_spec: str = "",
    colab_bin: str = "colab",
    global_opts: GlobalCliOptions | None = None,
    json_output: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> int:
    """Generate and print a VS Code Remote-SSH config block for an active session."""
    import colab_ssh_helper as ssh_helper

    try:
        forward_ports = (
            ssh_helper.parse_forward_ports(forward_ports_spec)
            if isinstance(forward_ports_spec, str) and forward_ports_spec.strip()
            else []
        )
    except ValueError as exc:
        _print_stderr_safe(f"端口转发参数无效：{exc}")
        return 1

    resolved_bin = resolve_colab_bin(colab_bin)
    if resolved_bin is None:
        _print_stderr_safe(f"未找到可执行文件 '{colab_bin}'。")
        return 1

    requested = session_target.strip() if isinstance(session_target, str) else ""
    if requested:
        if requested == "?":
            _print_stderr_safe("孤儿会话 ([?]) 无法生成 SSH 配置，请使用具名会话。")
            return 1
        target_session = requested
    else:
        env = build_colab_env()
        ok, sessions, err = fetch_active_sessions(
            resolved_bin, env, global_opts, runner=runner
        )
        if not ok:
            _print_stderr_safe(f"查询现有会话失败：{err}")
            return 1
        named_sessions = [s for s in sessions if s.name and s.name != "?"]
        gpu_sessions = [s for s in named_sessions if s.hardware in SUPPORTED_GPUS]
        if gpu_sessions:
            target_session = gpu_sessions[0].name
        elif named_sessions:
            target_session = named_sessions[0].name
        else:
            if sessions:
                _print_stderr_safe(
                    "当前仅检测到孤儿会话 ([?])，无法自动导出 SSH 配置；请先创建具名会话或显式指定会话名。"
                )
            else:
                _print_stderr_safe("当前没有活跃的 GPU 会话。")
            return 1

    try:
        alias, block = ssh_helper.build_vscode_ssh_config_entry(
            resolved_bin,
            target_session,
            forward_ports=forward_ports,
            global_opts=global_opts,
        )
    except ValueError as exc:
        _print_stderr_safe(f"生成 SSH 配置失败：{exc}")
        return 1

    if json_output:
        payload = {
            "ok": True,
            "session_name": target_session,
            "host_alias": alias,
            "forward_ports": [list(pair) for pair in forward_ports],
            "config": block,
        }
        _print_stdout_safe(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print_stdout_safe(block)
    return 0


def notify_success(
    result: GrabSuccess,
    *,
    open_browser: bool = True,
    desktop_notify: bool = True,
    sound: bool = True,
    sound_mode: str = "chime",
    voice_notify: bool = False,
    voice_text_template: str | None = None,
    webhook_url: str | None = None,
    webhook_provider: str = "auto",
    telegram_chat_id: str | None = None,
    notify_cmd: str | None = None,
    notify_title_template: str | None = None,
    copy_url: bool = False,
    clipboard_fn: Callable[[str], bool] = copy_to_clipboard,
    clock: Callable[[], datetime] = now_bjt,
    browser_opener: Callable[..., bool] = webbrowser.open,
    log_callback: Callable[[str, str], None] | None = None,
    on_success_callback: Callable[[GrabSuccess], None] | None = None,
) -> None:
    """Print success banner and trigger enabled notification channels."""
    now_dt = clock()
    title = format_notify_title(
        notify_title_template, result, clock=lambda: now_dt
    )
    lines = [
        f"型号: {result.gpu}",
        f"会话名: {result.session_name}",
    ]
    if result.endpoint:
        lines.append(f"Endpoint: {result.endpoint}")
    if result.url:
        lines.append(f"Colab URL: {result.url}")
    if result.bound_notebook:
        lines.append(
            f"模式: {result.binding_note or '已绑定目标笔记本会话（打开即自动接入）'}"
        )
    if result.recovered_after_timeout:
        lines.append("说明: 申请请求超时后在服务端核对到已成功分配。")
    if result.reused_existing:
        lines.append("说明: 已直接复用当前服务端活跃会话。")
    lines.append(f"时间: {_format_bjt(now_dt)} BJT")
    body = "\n".join(lines)

    banner = "=" * 60
    banner_text = f"\n{banner}\n[SUCCESS] {title}\n{body}\n{banner}\n"
    if sys.stdout is not None:
        try:
            print(banner_text, flush=True)
        except OSError:
            pass
    if log_callback is not None:
        log_callback("SUCCESS", f"[{_format_bjt(now_dt)} BJT] [SUCCESS] {title}\n{body}")

    if copy_url and result.url:
        try:
            copied = clipboard_fn(result.url)
        except Exception as exc:
            log(
                f"复制 Colab URL 到剪贴板失败（不影响已抢到的卡）：{exc}",
                clock=clock,
                level="WARN",
                log_callback=log_callback,
            )
        else:
            if copied:
                log("已将 Colab URL 复制到剪贴板。", clock=clock, log_callback=log_callback)
            else:
                log(
                    "未能复制 Colab URL 到剪贴板（不影响已抢到的卡）。",
                    clock=clock,
                    level="WARN",
                    log_callback=log_callback,
                )

    if open_browser and result.url:
        open_session_in_browser(
            result.url,
            opener=browser_opener,
            clock=clock,
            log_callback=log_callback,
        )

    secondary_tasks: list[Callable[[], list[tuple[str, str]]]] = []

    if sound:

        def _sound_task() -> list[tuple[str, str]]:
            play_alert_sound(mode=sound_mode)
            return []

        secondary_tasks.append(_sound_task)

    if voice_notify:
        voice_text = format_voice_text(
            voice_text_template, result, clock=lambda: now_dt
        )

        def _voice_task() -> list[tuple[str, str]]:
            try:
                send_voice_notification(voice_text)
            except Exception as exc:
                return [("WARN", f"语音播报失败（不影响已抢到的卡）：{exc}")]
            return []

        secondary_tasks.append(_voice_task)

    if desktop_notify:

        def _desktop_task() -> list[tuple[str, str]]:
            try:
                send_desktop_notification(title, body)
            except Exception as exc:
                return [("WARN", f"桌面通知发送失败（不影响已抢到的卡）：{exc}")]
            return []

        secondary_tasks.append(_desktop_task)

    if webhook_url:

        def _webhook_task() -> list[tuple[str, str]]:
            try:
                send_webhook(
                    webhook_url,
                    title,
                    body,
                    provider=webhook_provider,
                    telegram_chat_id=telegram_chat_id,
                    click_url=result.url,
                )
                return [("INFO", "Webhook 通知发送成功。")]
            except (urllib.error.URLError, OSError, ValueError) as exc:
                safe_err = _sanitize_webhook_error(exc, webhook_url)
                return [("WARN", f"Webhook 通知发送失败（不影响已抢到的卡）：{safe_err}")]

        secondary_tasks.append(_webhook_task)

    if notify_cmd:

        def _notify_cmd_task() -> list[tuple[str, str]]:
            try:
                run_notify_command(notify_cmd, result, title, body)
            except Exception as exc:
                return [("WARN", f"自定义通知命令执行失败（不影响已抢到的卡）：{exc}")]
            return []

        secondary_tasks.append(_notify_cmd_task)

    if len(secondary_tasks) == 1:
        for level, msg in secondary_tasks[0]():
            log(msg, clock=clock, level=level, log_callback=log_callback)
    elif len(secondary_tasks) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(task) for task in secondary_tasks]
            concurrent.futures.wait(futures)
        for fut in futures:
            for level, msg in fut.result():
                log(msg, clock=clock, level=level, log_callback=log_callback)

    if on_success_callback is not None:
        on_success_callback(result)


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def _warn_burn_rate_and_balance(
    resolved_bin: str,
    gpus: Sequence[str],
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None,
    *,
    low_ccu_warn_threshold: float,
    clock: Callable[[], datetime],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    log_callback: Callable[[str, str], None] | None,
) -> None:
    """Best-effort warning for high-CU models and low Compute Units balance."""
    try:
        import colab_auto_ops as ops
    except Exception as exc:
        log(
            f"无法加载运维模块检查费率与余额（不阻断抢卡）：{exc}",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
        return

    high_burn_notes: list[str] = []
    for gpu in gpus:
        spec = ops.get_hardware_spec(gpu)
        if spec is not None and (
            gpu.strip().upper() in {"A100", "G4", "H100", "V6E1"}
            or spec.est_cu_per_hour >= 5.0
        ):
            high_burn_notes.append(f"{spec.key}≈{spec.est_cu_per_hour:.2f} CU/h")
    if high_burn_notes:
        log(
            "高消耗型号参考费率："
            + "，".join(high_burn_notes)
            + "（公开经验参考值，实际计费以 Colab 官方为准）。",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )

    try:
        usage_ok, usage_text = fetch_usage_info(
            resolved_bin, env, global_opts, runner=runner
        )
    except Exception as exc:
        log(
            f"查询账户 CU 余额异常（不阻断抢卡）：{exc}",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
        return

    if not usage_ok:
        log(
            f"查询账户 CU 余额失败（不阻断抢卡）：{usage_text}",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
        return

    ccu = ops.parse_ccu_balance(usage_text)
    if ccu is None:
        return
    if low_ccu_warn_threshold > 0 and ccu < low_ccu_warn_threshold:
        log(
            f"WARN: 当前剩余 Compute Units ({ccu:.2f}) 低于预警阈值 {low_ccu_warn_threshold:g}，请注意算力消耗！",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
    else:
        log(
            f"当前剩余 Compute Units: {ccu:.2f}",
            clock=clock,
            log_callback=log_callback,
        )


def _run_post_grab_pipeline(
    resolved_bin: str,
    result: GrabSuccess,
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None,
    *,
    mount_drive: bool,
    drive_mount_path: str,
    install_packages: str,
    exec_script: str,
    exec_timeout: float,
    clock: Callable[[], datetime],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    log_callback: Callable[[str, str], None] | None,
    stop_event: threading.Event | None = None,
) -> list[tuple[str, bool, str]]:
    """Run post-grab Drive mount / pip install / script exec hooks safely."""
    try:
        import colab_auto_ops as ops

        hook_kwargs: dict[str, Any] = {
            "mount_drive": mount_drive,
            "drive_mount_path": drive_mount_path or "/content/drive",
            "install_packages": install_packages,
            "exec_script": exec_script,
            "exec_timeout": exec_timeout,
            "clock": clock,
            "runner": runner,
            "log_callback": log_callback,
        }
        try:
            sig = inspect.signature(ops.run_post_grab_hooks)
            params = sig.parameters
            if "stop_event" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                hook_kwargs["stop_event"] = stop_event
        except (TypeError, ValueError):
            pass

        hook_results = ops.run_post_grab_hooks(
            resolved_bin,
            result.session_name,
            env,
            global_opts,
            **hook_kwargs,
        )
    except Exception as exc:
        log(
            f"执行抢卡后自动化流水线失败（不影响已抢到的卡）：{exc}",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
        return []

    for step_name, step_ok, step_detail in hook_results:
        log(
            f"抢卡后钩子 [{step_name}] {'成功' if step_ok else '失败'}: {step_detail}",
            clock=clock,
            level="INFO" if step_ok else "WARN",
            log_callback=log_callback,
        )
    return hook_results


def _emit_json_success(
    grabbed_results: Sequence[GrabSuccess],
    *,
    grabbed_count: int,
    effective_target: int,
    round_num: int,
    clock: Callable[[], datetime],
) -> None:
    """Print one structured JSON line on final grab success if stdout is available."""
    if sys.stdout is None or not grabbed_results:
        return
    last = grabbed_results[-1]
    payload: dict[str, object] = {
        "ok": True,
        "event": "grab_success",
        "gpu": last.gpu,
        "session_name": last.session_name,
        "endpoint": last.endpoint,
        "url": last.url,
        "recovered_after_timeout": last.recovered_after_timeout,
        "reused_existing": last.reused_existing,
        "bound_notebook": last.bound_notebook,
        "binding_note": last.binding_note,
        "grabbed_count": grabbed_count,
        "target_count": effective_target,
        "round_num": round_num,
        "timestamp_bjt": _format_bjt(clock()),
    }
    if len(grabbed_results) > 1:
        payload["results"] = [asdict(item) for item in grabbed_results]
    try:
        print(json.dumps(payload, ensure_ascii=False), flush=True)
    except OSError:
        pass


def _guard_status_payload(pacer: Any, max_attempts_per_hour: int) -> dict[str, object]:
    """Return a normalized `guard_status` snapshot dict for `status_callback` payloads."""
    if pacer is not None:
        summary = dict(pacer.status_summary())
        summary["enabled"] = True
        return summary
    return {
        "enabled": False,
        "attempts_last_hour": 0,
        "max_attempts_per_hour": max(0, int(max_attempts_per_hour)),
        "cooldowns": {},
        "consecutive_failed_rounds": 0,
        "backoff_remaining_sec": 0.0,
    }


def _run_auto_run_notebook_step(
    resolved_bin: str,
    session_name: str,
    env: Mapping[str, str],
    global_opts: GlobalCliOptions | None,
    *,
    auto_run_notebook_path: str,
    notebook_url: str | None,
    auto_run_timeout: float,
    auto_run_continue_on_error: bool = False,
    auto_run_cells: str = "",
    clock: Callable[[], datetime],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    log_callback: Callable[[str, str], None] | None,
    stop_event: threading.Event | None,
) -> None:
    """Best-effort kernel notebook execution after grab; never fails grab success."""
    if stop_event is not None and stop_event.is_set():
        log(
            "收到停止信号，跳过自动运行笔记（已抢到的显卡不受影响）。",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
        return
    runner_logged_failure = False

    def _tracked_log(lvl: str, line: str) -> None:
        nonlocal runner_logged_failure
        if lvl in ("WARN", "ERROR"):
            runner_logged_failure = True
        if log_callback is not None:
            log_callback(lvl, line)

    effective_cb = _tracked_log if log_callback is not None else None
    cells_spec = auto_run_cells.strip() if isinstance(auto_run_cells, str) else ""
    selected_cells: list[int] | None = None
    if cells_spec:
        try:
            import colab_auto_config as cfg_mod

            parsed_cells = cfg_mod.parse_auto_run_cells_spec(cells_spec)
            selected_cells = parsed_cells or None
        except ValueError as exc:
            log(
                f"[AutoRun] 自动运行单元范围无效（不影响已抢到的卡）：{exc}",
                clock=clock,
                level="WARN",
                log_callback=log_callback,
            )
            return

    scope_desc = (
        f"仅指定单元 {selected_cells}"
        if selected_cells is not None
        else "默认全部核心单元"
    )
    log(
        f"[AutoRun] 自动运行单元范围：{scope_desc}",
        clock=clock,
        log_callback=log_callback,
    )

    try:
        import colab_notebook_runner as nb_runner

        nb_kwargs: dict[str, Any] = {
            "notebook_path": auto_run_notebook_path,
            "notebook_url": notebook_url,
            "timeout": auto_run_timeout,
            "clock": clock,
            "runner": runner,
            "log_callback": effective_cb,
            "stop_event": stop_event,
        }
        try:
            sig = inspect.signature(nb_runner.run_notebook_on_session)
            params = sig.parameters
            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            if "continue_on_error" in params or has_var_kw:
                nb_kwargs["continue_on_error"] = bool(auto_run_continue_on_error)
            if "selected_cells" in params or has_var_kw:
                nb_kwargs["selected_cells"] = selected_cells
        except (TypeError, ValueError):
            pass

        nb_res = nb_runner.run_notebook_on_session(
            resolved_bin,
            session_name,
            env,
            global_opts,
            **nb_kwargs,
        )
    except Exception as exc:
        log(
            f"[AutoRun] 自动运行笔记异常（不影响已抢到的卡）：{exc}",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
        return

    if nb_res.ok:
        hint = f"（{nb_res.cells_hint}）" if nb_res.cells_hint else ""
        log(
            f"[AutoRun] 笔记自动运行完成 [{nb_res.source}]（{scope_desc}）{hint}: {nb_res.detail}",
            clock=clock,
            level="SUCCESS",
            log_callback=log_callback,
        )
    elif runner_logged_failure:
        log(
            "[AutoRun] 笔记自动运行未成功（不影响已抢到的卡，原因见上方提示）。",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
    else:
        log(
            f"[AutoRun] 笔记自动运行未成功（不影响已抢到的卡）：{nb_res.detail}",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )


def run_loop(
    *,
    gpus: Sequence[str],
    interval: float,
    windows: Sequence[tuple[int, int]],
    colab_bin: str = "colab",
    global_opts: GlobalCliOptions | None = None,
    session_prefix: str | None = None,
    high_mem: bool = False,
    assign_retries: int = 0,
    retry_backoff: float | None = None,
    skip_occupied: bool = True,
    reuse_existing: bool = False,
    reconcile_on_retryable_error: bool = False,
    reconcile_delay_sec: float = 3.0,
    poll_jitter_sec: float = 0.0,
    allow_cpu_fallback: bool = False,
    target_count: int = 1,
    request_timeout: float | None = None,
    subprocess_timeout: float = 150.0,
    open_browser: bool = True,
    notebook_url: str | None = None,
    bind_notebook_session: bool = True,
    colab_authuser: str = "",
    desktop_notify: bool = True,
    sound: bool = True,
    sound_mode: str = "chime",
    voice_notify: bool = False,
    voice_text_template: str | None = None,
    warn_high_burn_rate: bool = False,
    low_ccu_warn_threshold: float = 10.0,
    post_grab_mount_drive: bool = False,
    drive_mount_path: str = "/content/drive",
    post_grab_install_packages: str = "",
    post_grab_exec_script: str = "",
    post_grab_exec_timeout: float = 300.0,
    anti_flag_guard: bool = True,
    inter_gpu_delay_sec: float = 0.0,
    adaptive_backoff: bool = True,
    max_backoff_sec: float = 300.0,
    gpu_cooldown_sec: float = 300.0,
    max_attempts_per_hour: int = 60,
    auto_run_notebook: bool = False,
    auto_run_mode: str = "kernel",
    auto_run_notebook_path: str = "",
    auto_run_timeout: float = 300.0,
    auto_run_continue_on_error: bool = False,
    auto_run_cells: str = "",
    auto_regrab: bool = False,
    json_output: bool = False,
    webhook_url: str | None = None,
    webhook_provider: str = "auto",
    telegram_chat_id: str | None = None,
    notify_cmd: str | None = None,
    notify_title_template: str | None = None,
    copy_url: bool = False,
    clipboard_fn: Callable[[str], bool] = copy_to_clipboard,
    dry_run: bool = False,
    once: bool = False,
    clock: Callable[[], datetime] = now_bjt,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    browser_opener: Callable[..., bool] = webbrowser.open,
    stop_event: threading.Event | None = None,
    log_callback: Callable[[str, str], None] | None = None,
    status_callback: Callable[[dict[str, object]], None] | None = None,
    on_success_callback: Callable[[GrabSuccess], None] | None = None,
) -> int:
    """Run the scheduled polling loop until target accelerators are grabbed or stopped."""
    effective_target = max(1, int(target_count))
    resolved_bin = resolve_colab_bin(colab_bin)
    if resolved_bin is None:
        log(f"未找到可执行文件 '{colab_bin}'。", clock=clock, level="ERROR", log_callback=log_callback)
        _emit_status(
            status_callback,
            {
                "state": "error",
                "round_num": 0,
                "grabbed_count": 0,
                "target_count": effective_target,
                "error": f"未找到可执行文件 '{colab_bin}'",
                "guard_status": _guard_status_payload(None, max_attempts_per_hour),
            },
        )
        if sys.stderr is not None:
            try:
                print(
                    "请先安装并登录 google-colab-cli：\n"
                    "  .\\start.cmd                       # 或 uv sync --directory colab-auto\n"
                    "  .\\colab.cmd sessions              # 首次运行完成 OAuth 登录\n"
                    "  uv tool install google-colab-cli   # 或全局安装 google-colab-cli",
                    file=sys.stderr,
                    flush=True,
                )
            except OSError:
                pass
        return 1

    env = build_colab_env(
        request_timeout=request_timeout,
        assign_retries=assign_retries,
        retry_backoff=retry_backoff,
    )
    log(
        f"启动 Colab 抢卡脚本 | 顺序={' -> '.join(gpus)} | 间隔={interval:g}s | "
        f"北京时间窗口={format_windows(windows)} | COLAB_CLI_ASSIGN_RETRIES={env['COLAB_CLI_ASSIGN_RETRIES']}",
        clock=clock,
        log_callback=log_callback,
    )

    pacer: Any = None
    if anti_flag_guard:
        import colab_grab_guard as guard_mod

        if monotonic_fn is time.monotonic:
            pacer_monotonic: Callable[[], float] = time.monotonic
        else:
            probe_a = float(monotonic_fn())
            probe_b = float(monotonic_fn())
            if probe_b != probe_a:
                # Stateful call-counter mocks (e.g. FakeMono) must not be incremented by pacer reads.
                clock_origin = clock().astimezone(BJT)

                def _clock_derived_mono() -> float:
                    return max(
                        0.0, (clock().astimezone(BJT) - clock_origin).total_seconds()
                    )

                pacer_monotonic = _clock_derived_mono
            else:
                pacer_monotonic = monotonic_fn

        pacer = guard_mod.GrabPacer(
            enabled=True,
            inter_gpu_delay_sec=inter_gpu_delay_sec,
            adaptive_backoff=adaptive_backoff,
            max_backoff_sec=max_backoff_sec,
            gpu_cooldown_sec=gpu_cooldown_sec,
            max_attempts_per_hour=max_attempts_per_hour,
            monotonic_fn=pacer_monotonic,
        )

    effective_auto_run_mode = (auto_run_mode or "kernel").strip().lower() or "kernel"
    if auto_run_notebook and effective_auto_run_mode not in ("kernel", "browser_script", "both"):
        log(
            f"[AutoRun] 无效的自动运行模式 {auto_run_mode!r}，将跳过自动运行。",
            clock=clock,
            level="WARN",
            log_callback=log_callback,
        )
        effective_auto_run_mode = ""

    if warn_high_burn_rate and not dry_run:
        _warn_burn_rate_and_balance(
            resolved_bin,
            gpus,
            env,
            global_opts,
            low_ccu_warn_threshold=low_ccu_warn_threshold,
            clock=clock,
            runner=runner,
            log_callback=log_callback,
        )

    has_post_hooks = bool(
        post_grab_mount_drive
        or (post_grab_install_packages and post_grab_install_packages.strip())
        or (post_grab_exec_script and post_grab_exec_script.strip())
    )

    round_num = 0
    grabbed_count = 0
    grabbed_results: list[GrabSuccess] = []
    waiting_logged = False
    while True:
        if stop_event is not None and stop_event.is_set():
            log("收到停止信号，已停止抢卡。", clock=clock, level="WARN", log_callback=log_callback)
            _emit_status(
                status_callback,
                {
                    "state": "stopped",
                    "round_num": round_num,
                    "grabbed_count": grabbed_count,
                    "target_count": effective_target,
                    "guard_status": _guard_status_payload(pacer, max_attempts_per_hour),
                },
            )
            return 0

        current = clock()
        if not is_in_window(current, windows):
            next_start = next_window_start(current, windows)
            wait_seconds = max(0.0, (next_start - current.astimezone(BJT)).total_seconds())
            _emit_status(
                status_callback,
                {
                    "state": "waiting_window",
                    "round_num": round_num,
                    "grabbed_count": grabbed_count,
                    "target_count": effective_target,
                    "next_window": _format_bjt(next_start),
                    "wait_seconds": wait_seconds,
                    "guard_status": _guard_status_payload(pacer, max_attempts_per_hour),
                },
            )
            if not waiting_logged:
                log(
                    f"当前不在运行窗口 ({format_windows(windows)})，"
                    f"将休眠等待至 {_format_bjt(next_start)} BJT（约 {wait_seconds / 60:.1f} 分钟）。",
                    clock=clock,
                    log_callback=log_callback,
                )
                waiting_logged = True
            if once or dry_run:
                _emit_status(
                    status_callback,
                    {
                        "state": "stopped",
                        "round_num": round_num,
                        "grabbed_count": grabbed_count,
                        "target_count": effective_target,
                        "guard_status": _guard_status_payload(pacer, max_attempts_per_hour),
                    },
                )
                return 0
            completed = sleep_interruptible(
                wait_seconds,
                max_chunk=60.0,
                clock=clock,
                sleep_fn=sleep_fn,
                stop_event=stop_event,
            )
            if not completed:
                log("收到停止信号，已停止抢卡。", clock=clock, level="WARN", log_callback=log_callback)
                _emit_status(
                    status_callback,
                    {
                        "state": "stopped",
                        "round_num": round_num,
                        "grabbed_count": grabbed_count,
                        "target_count": effective_target,
                        "guard_status": _guard_status_payload(pacer, max_attempts_per_hour),
                    },
                )
                return 0
            continue

        if waiting_logged and pacer is not None:
            pacer.reset_window_streak()
        waiting_logged = False
        round_num += 1
        _emit_status(
            status_callback,
            {
                "state": "checking",
                "round_num": round_num,
                "grabbed_count": grabbed_count,
                "target_count": effective_target,
                "guard_status": _guard_status_payload(pacer, max_attempts_per_hour),
            },
        )
        round_start = monotonic_fn()
        round_meta: dict[str, Any] = {}
        result = run_one_round(
            resolved_bin,
            gpus,
            windows,
            env=env,
            global_opts=global_opts,
            session_prefix=session_prefix,
            high_mem=high_mem,
            subprocess_timeout=subprocess_timeout,
            notebook_url=notebook_url,
            bind_notebook_session=bind_notebook_session,
            colab_authuser=colab_authuser,
            dry_run=dry_run,
            skip_occupied=skip_occupied,
            reuse_existing=reuse_existing,
            reconcile_on_retryable_error=reconcile_on_retryable_error,
            reconcile_delay_sec=reconcile_delay_sec,
            allow_cpu_fallback=allow_cpu_fallback,
            guard=pacer,
            inter_gpu_delay_sec=inter_gpu_delay_sec,
            round_meta=round_meta,
            base_interval=interval,
            clock=clock,
            sleep_fn=sleep_fn,
            runner=runner,
            stop_event=stop_event,
            log_callback=log_callback,
            status_callback=status_callback,
        )

        if stop_event is not None and stop_event.is_set() and result is None:
            log("收到停止信号，已停止抢卡。", clock=clock, level="WARN", log_callback=log_callback)
            _emit_status(
                status_callback,
                {
                    "state": "stopped",
                    "round_num": round_num,
                    "grabbed_count": grabbed_count,
                    "target_count": effective_target,
                    "guard_status": _guard_status_payload(pacer, max_attempts_per_hour),
                },
            )
            return 0

        if result is not None:
            drive_kernel_browser_fallback = False
            drive_target_from_path = False
            if auto_run_notebook:
                if (
                    effective_auto_run_mode in ("kernel", "both")
                    and open_browser
                    and result.url
                ):
                    import colab_notebook_runner as nb_runner

                    _drive_target_url, drive_target_id = nb_runner.resolve_effective_drive_target(
                        auto_run_notebook_path, notebook_url
                    )
                    if drive_target_id:
                        drive_kernel_browser_fallback = True
                        drive_target_from_path = bool(
                            auto_run_notebook_path
                            and nb_runner._strip_path_quotes(auto_run_notebook_path)
                            .lower()
                            .startswith(("http://", "https://"))
                        )

                if (
                    effective_auto_run_mode in ("browser_script", "both")
                    or drive_kernel_browser_fallback
                ) and result.url:
                    import colab_notebook_runner as nb_runner

                    result = replace(result, url=nb_runner.append_autorun_hash(result.url))

                if drive_kernel_browser_fallback:
                    src_desc = (
                        "「本地/云端笔记路径」中填写了 Google Drive 链接"
                        if drive_target_from_path
                        else "未填本地/云端路径且目标为 Google Drive 链接"
                    )
                    mode_label = (
                        "双重模式"
                        if effective_auto_run_mode == "both"
                        else "内核直接执行"
                    )
                    log(
                        f"[AutoRun] 检测到「{mode_label}」模式下{src_desc}："
                        "私有 Drive 笔记本受 drive.file 策略限制无法由内核直链下载，已自动附加 #colab_auto_run=1 "
                        "交由浏览器油猴脚本运行（请确认浏览器已安装并启用 colab_autorun.user.js v1.3.0）；"
                        "如需无浏览器内核执行，请选择本地 .ipynb 文件或填写挂载 Drive (/content/drive/MyDrive/...) 路径，"
                        "或将运行方式切换为「浏览器油猴脚本」。",
                        clock=clock,
                        log_callback=log_callback,
                    )

            grabbed_count += 1
            grabbed_results.append(result)
            notify_success(
                result,
                open_browser=open_browser,
                desktop_notify=desktop_notify,
                sound=sound,
                sound_mode=sound_mode,
                voice_notify=voice_notify,
                voice_text_template=voice_text_template,
                webhook_url=webhook_url,
                webhook_provider=webhook_provider,
                telegram_chat_id=telegram_chat_id,
                notify_cmd=notify_cmd,
                notify_title_template=notify_title_template,
                copy_url=copy_url,
                clipboard_fn=clipboard_fn,
                clock=clock,
                browser_opener=browser_opener,
                log_callback=log_callback,
                on_success_callback=on_success_callback,
            )
            if not dry_run and result.session_name and has_post_hooks:
                _run_post_grab_pipeline(
                    resolved_bin,
                    result,
                    env,
                    global_opts,
                    mount_drive=post_grab_mount_drive,
                    drive_mount_path=drive_mount_path,
                    install_packages=post_grab_install_packages,
                    exec_script=post_grab_exec_script,
                    exec_timeout=post_grab_exec_timeout,
                    clock=clock,
                    runner=runner,
                    log_callback=log_callback,
                    stop_event=stop_event,
                )
            if (
                not dry_run
                and auto_run_notebook
                and effective_auto_run_mode in ("kernel", "both")
                and not drive_kernel_browser_fallback
                and result.session_name
            ):
                _run_auto_run_notebook_step(
                    resolved_bin,
                    result.session_name,
                    env,
                    global_opts,
                    auto_run_notebook_path=auto_run_notebook_path,
                    notebook_url=notebook_url,
                    auto_run_timeout=auto_run_timeout,
                    auto_run_continue_on_error=auto_run_continue_on_error,
                    auto_run_cells=auto_run_cells,
                    clock=clock,
                    runner=runner,
                    log_callback=log_callback,
                    stop_event=stop_event,
                )
            if grabbed_count >= effective_target:
                if json_output:
                    _emit_json_success(
                        grabbed_results,
                        grabbed_count=grabbed_count,
                        effective_target=effective_target,
                        round_num=round_num,
                        clock=clock,
                    )
                _emit_status(
                    status_callback,
                    {
                        "state": "success",
                        "round_num": round_num,
                        "grabbed_count": grabbed_count,
                        "target_count": effective_target,
                        "last_result": result,
                        "guard_status": _guard_status_payload(pacer, max_attempts_per_hour),
                    },
                )
                return 0
            _emit_status(
                status_callback,
                {
                    "state": "grabbed_partial",
                    "round_num": round_num,
                    "grabbed_count": grabbed_count,
                    "target_count": effective_target,
                    "last_result": result,
                    "guard_status": _guard_status_payload(pacer, max_attempts_per_hour),
                },
            )
            log(
                f"已抢到第 {grabbed_count}/{effective_target} 张卡，将继续下一轮抢卡。",
                clock=clock,
                log_callback=log_callback,
            )

        if once or dry_run:
            _emit_status(
                status_callback,
                {
                    "state": "stopped",
                    "round_num": round_num,
                    "grabbed_count": grabbed_count,
                    "target_count": effective_target,
                    "guard_status": _guard_status_payload(pacer, max_attempts_per_hour),
                },
            )
            return 0

        elapsed = monotonic_fn() - round_start
        if pacer is not None:
            had_success = result is not None
            had_rate_limit = bool(round_meta.get("had_rate_limit", False))
            failure_kinds = round_meta.get("failure_kinds") or []
            all_cooled_or_412 = (not had_success) and (
                bool(round_meta.get("all_cooled_down"))
                or bool(round_meta.get("all_occupied"))
                or float(round_meta.get("budget_wait", 0.0) or 0.0) > 0.0
                or (
                    float(getattr(pacer, "gpu_cooldown_sec", 0.0) or 0.0) > 0.0
                    and bool(failure_kinds)
                    and not had_rate_limit
                    and all(
                        k in ("too_many_sessions", "not_entitled")
                        for k in failure_kinds
                    )
                )
            )
            target_interval = pacer.on_round_complete(
                had_success,
                interval,
                had_rate_limit=had_rate_limit,
                all_cooled_or_412=all_cooled_or_412,
            )
            if not is_in_window(clock(), windows):
                continue
            budget_dec = pacer.check_budget()
            budget_wait = max(
                float(round_meta.get("budget_wait", 0.0) or 0.0),
                0.0 if budget_dec.allow else float(budget_dec.wait_seconds),
            )
            if not had_success and not reuse_existing and not allow_cpu_fallback:
                unoccupied_candidates = round_meta.get("unoccupied_candidates")
                if isinstance(unoccupied_candidates, list) and unoccupied_candidates:
                    raw_cd = pacer.earliest_cooldown_wait(unoccupied_candidates)
                    if bool(round_meta.get("had_occupied_targets")) and raw_cd > 0.0:
                        cooldown_wait = min(raw_cd, max(interval * 2.0, 60.0))
                    else:
                        cooldown_wait = raw_cd
                else:
                    cooldown_wait = pacer.earliest_cooldown_wait(gpus)
            else:
                cooldown_wait = 0.0
            guard_summary = pacer.status_summary()
            backoff_remaining = float(guard_summary.get("backoff_remaining_sec", 0.0) or 0.0)
            base_wait = (
                target_interval - elapsed
                if elapsed < target_interval
                else min(5.0, interval)
            )
            wait = max(base_wait, budget_wait, cooldown_wait, backoff_remaining)
        else:
            if not is_in_window(clock(), windows):
                continue
            wait = interval - elapsed if elapsed < interval else min(5.0, interval)

        if poll_jitter_sec > 0:
            wait += random.uniform(0.0, poll_jitter_sec)
        until_end = seconds_until_window_end(clock(), windows)
        if until_end > 0:
            wait = min(wait, until_end)
        wait_clamped = max(0.0, wait)
        if pacer is not None and wait_clamped > interval + poll_jitter_sec + 0.5:
            log(
                f"[防风控] 进入节流/退避休眠 {wait_clamped:.1f}s 后继续下一轮...",
                clock=clock,
                log_callback=log_callback,
            )
        _emit_status(
            status_callback,
            {
                "state": "sleeping",
                "round_num": round_num,
                "grabbed_count": grabbed_count,
                "target_count": effective_target,
                "wait_seconds": wait_clamped,
                "guard_status": _guard_status_payload(pacer, max_attempts_per_hour),
            },
        )
        completed = sleep_interruptible(
            wait_clamped,
            max_chunk=5.0,
            clock=clock,
            sleep_fn=sleep_fn,
            stop_event=stop_event,
        )
        if not completed:
            log("收到停止信号，已停止抢卡。", clock=clock, level="WARN", log_callback=log_callback)
            _emit_status(
                status_callback,
                {
                    "state": "stopped",
                    "round_num": round_num,
                    "grabbed_count": grabbed_count,
                    "target_count": effective_target,
                    "guard_status": _guard_status_payload(pacer, max_attempts_per_hour),
                },
            )
            return 0


def build_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser."""
    import colab_notebook_runner as nb_runner

    parser = argparse.ArgumentParser(
        description=(
            "Colab 定时抢卡脚本：使用 COLAB_CLI_ASSIGN_RETRIES=0，"
            "默认每 30 秒按 L4 -> A100 -> G4 顺序申请并跳过已占型号，"
            "只在北京时间 06:00-11:00 与 14:00-20:00 运行。"
        )
    )
    parser.add_argument(
        "--gpus",
        default=",".join(DEFAULT_GPUS),
        help="按优先级排列的 GPU/TPU 型号（支持 T4,L4,G4,A100,H100,V5E1,V6E1，逗号分隔，默认: L4,A100,G4）",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL,
        help="每轮申请间隔秒数（默认: 30）",
    )
    parser.add_argument(
        "--windows",
        default="6-11,14-20",
        help="北京时间 (UTC+8) 运行小时窗口，半开区间（默认: 6-11,14-20）",
    )
    parser.add_argument(
        "--session-prefix",
        default=None,
        help="可选会话名前缀；默认不传 -s，由 colab new 自动生成会话名",
    )
    parser.add_argument(
        "--high-mem",
        action="store_true",
        help="向 colab new 传递 --high-mem（仅对支持的机型生效）",
    )
    parser.add_argument(
        "--assign-retries",
        type=int,
        default=0,
        help="设置 COLAB_CLI_ASSIGN_RETRIES（默认: 0，快速失败由脚本轮询）",
    )
    parser.add_argument(
        "--retry-backoff",
        type=float,
        default=None,
        help="可选：设置 COLAB_CLI_RETRY_BACKOFF（秒）",
    )
    parser.add_argument(
        "--no-skip-occupied",
        action="store_true",
        help="禁用跳过已占型号逻辑，每轮尝试目标列表中的全部型号",
    )
    parser.add_argument(
        "--reuse-existing",
        action="store_true",
        help="若服务端已有匹配优先级列表的活跃会话，直接复用并连接，不再发起 colab new",
    )
    parser.add_argument(
        "--reconcile-retryable",
        action="store_true",
        help="遇到 429/502/503/504/断连等可重试错误时，等待后核对云端是否已实际分配",
    )
    parser.add_argument(
        "--reconcile-delay",
        type=float,
        default=3.0,
        help="可重试错误后核对云端会话前的等待秒数（默认: 3.0）",
    )
    parser.add_argument(
        "--jitter",
        type=float,
        default=0.0,
        help="轮询间隔附加的随机抖动上限秒数 [0, jitter]（默认: 0）",
    )
    parser.add_argument(
        "--allow-cpu-fallback",
        action="store_true",
        help="本轮目标 GPU/TPU 全部申请失败时，尝试申请 CPU 会话作为保底",
    )
    parser.add_argument(
        "--target-count",
        type=int,
        default=1,
        help="目标抢卡数量，达到后自动停止（默认: 1）",
    )
    parser.add_argument(
        "--request-timeout",
        type=float,
        default=None,
        help="可选：设置 COLAB_CLI_REQUEST_TIMEOUT（秒）",
    )
    parser.add_argument(
        "--subprocess-timeout",
        type=float,
        default=150.0,
        help="单次 colab new 子进程超时秒数（默认: 150）",
    )
    parser.add_argument(
        "--colab-bin",
        default="colab",
        help="colab CLI 可执行文件名称或路径（默认: colab）",
    )
    parser.add_argument(
        "--auth",
        choices=("oauth2", "adc"),
        default=None,
        help="透传给 colab 的全局 --auth 参数",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="透传给 colab 的全局 --config 会话状态文件路径",
    )
    parser.add_argument(
        "--public-api",
        action="store_true",
        help="透传给 colab 的全局 --public-api 标志",
    )
    parser.add_argument(
        "--webhook",
        default=os.getenv("COLAB_GRAB_WEBHOOK"),
        help="抢卡成功通知 Webhook URL（也可通过环境变量 COLAB_GRAB_WEBHOOK 设置）",
    )
    parser.add_argument(
        "--webhook-provider",
        choices=WEBHOOK_PROVIDERS,
        default="auto",
        help="指定 Webhook 推送协议类型（默认: auto 自动识别）",
    )
    parser.add_argument(
        "--telegram-chat-id",
        default=os.getenv("COLAB_GRAB_TELEGRAM_CHAT_ID"),
        help="Telegram Bot 推送目标 Chat ID（也可通过环境变量 COLAB_GRAB_TELEGRAM_CHAT_ID 设置）",
    )
    parser.add_argument(
        "--notify-cmd",
        default=os.getenv("COLAB_GRAB_NOTIFY_CMD"),
        help="抢卡成功后执行的自定义通知命令（也可通过 COLAB_GRAB_NOTIFY_CMD 设置）",
    )
    parser.add_argument(
        "--notify-title",
        default=None,
        help="自定义通知标题模板（支持 {gpu} {session} {endpoint} {time}）",
    )
    parser.add_argument(
        "--no-sound",
        action="store_true",
        help="关闭声音提示",
    )
    parser.add_argument(
        "--sound-mode",
        choices=SOUND_MODES,
        default="chime",
        help="提示音模式：chime（三音阶）、beep（单音）、urgent（双连响）",
    )
    parser.add_argument(
        "--voice-notify",
        action="store_true",
        help="抢卡成功后使用系统语音播报 (Windows TTS / macOS say)",
    )
    parser.add_argument(
        "--voice-text",
        default=None,
        help="自定义语音播报文本模板（支持 {gpu} {session} {endpoint} {time}）",
    )
    parser.add_argument(
        "--warn-high-burn-rate",
        action="store_true",
        help="启动抢卡前提示高算力参考 CU/h 费率，并检查余额是否低于预警阈值",
    )
    parser.add_argument(
        "--low-ccu-warn",
        type=float,
        default=10.0,
        help="低 Compute Units 余额预警阈值（默认: 10.0，设为 0 关闭）",
    )
    parser.add_argument(
        "--mount-drive",
        action="store_true",
        help="抢卡成功后自动执行 colab drivemount 挂载 Google Drive",
    )
    parser.add_argument(
        "--drive-mount-path",
        default="/content/drive",
        help="抢卡后挂载 Google Drive 的目标路径（默认: /content/drive）",
    )
    parser.add_argument(
        "--post-install",
        default="",
        help="抢卡成功后自动安装的 Python 包列表（逗号或空格分隔）",
    )
    parser.add_argument(
        "--post-exec",
        default="",
        help="抢卡成功后自动上传并执行的本地脚本路径",
    )
    parser.add_argument(
        "--post-exec-timeout",
        type=float,
        default=300.0,
        help="抢卡后自动执行脚本的超时秒数（默认: 300）",
    )
    parser.add_argument(
        "--no-anti-flag",
        action="store_true",
        help="禁用防风控节流与退避保护（不推荐）",
    )
    parser.add_argument(
        "--inter-gpu-delay",
        type=float,
        default=2.5,
        help="同轮切换不同 GPU/TPU 型号前的随机间隔基准秒数（默认: 2.5，设为 0 关闭）",
    )
    parser.add_argument(
        "--no-adaptive-backoff",
        action="store_true",
        help="禁用连续失败轮次的自适应指数退避",
    )
    parser.add_argument(
        "--max-backoff",
        type=float,
        default=300.0,
        help="自适应退避及限流冷却最大上限秒数（默认: 300）",
    )
    parser.add_argument(
        "--gpu-cooldown",
        type=float,
        default=300.0,
        help="单型号遭遇 412/无资格等错误后的冷却跳过秒数（默认: 300）",
    )
    parser.add_argument(
        "--max-attempts-per-hour",
        type=int,
        default=60,
        help="滚动 1 小时内最大分配尝试次数上限（默认: 60，设为 0 关闭限制）",
    )
    parser.add_argument(
        "--auto-run-notebook",
        action="store_true",
        help="抢卡成功后自动运行笔记本",
    )
    parser.add_argument(
        "--auto-run-mode",
        choices=nb_runner.AUTO_RUN_MODES,
        default="kernel",
        help="自动运行模式：kernel（内核直接执行 .ipynb/.py）、browser_script（浏览器油猴脚本标记）、both（双重模式）",
    )
    parser.add_argument(
        "--auto-run-file",
        default="",
        help="可选：指定自动运行的本地 .ipynb/.py 文件路径或远端 VM 路径（/content/... 或 /drive/...）",
    )
    parser.add_argument(
        "--auto-run-timeout",
        type=float,
        default=300.0,
        help="自动运行笔记本超时秒数（默认: 300）",
    )
    parser.add_argument(
        "--auto-run-cells",
        default="",
        help="可选：仅自动运行指定代码单元编号（1 起始，如 1、1,2 或 1-3）；留空则按默认跳过标记规则运行全部单元",
    )
    parser.add_argument(
        "--auto-run-continue-on-error",
        action="store_true",
        help="内核自动运行 .ipynb 时，单单元报错后继续执行后续单元",
    )
    parser.add_argument(
        "--auto-regrab",
        action="store_true",
        help="（与配置/GUI 联动）当保活确认会话已释放时自动重新抢卡",
    )
    parser.add_argument(
        "--no-desktop-notify",
        action="store_true",
        help="关闭系统桌面弹窗通知",
    )
    parser.add_argument(
        "--no-open-browser",
        action="store_true",
        help="关闭抢卡成功后自动在浏览器打开会话链接（默认自动打开）",
    )
    parser.add_argument(
        "--copy-url",
        action="store_true",
        help="抢卡成功后自动将 Colab URL 复制到剪贴板",
    )
    parser.add_argument(
        "--notebook-url",
        default=os.getenv("COLAB_GRAB_NOTEBOOK_URL"),
        help="可选：指定要附着的 Colab 笔记本链接（如 https://colab.research.google.com/drive/...）",
    )
    parser.add_argument(
        "--no-bind-notebook",
        action="store_true",
        help="禁用抢卡时原生笔记本 nbh 绑定与 /api/sessions 预注册，退回旧版纯 colab new 分配",
    )
    parser.add_argument(
        "--authuser",
        default="",
        help="可选：Google 多账号浏览器的账号索引（如 0、1），附加到打开的 Colab URL",
    )
    parser.add_argument(
        "--open-session",
        nargs="?",
        const="auto",
        default=None,
        metavar="TARGET",
        help="直接打开已抢到的活跃会话链接（可填会话名、GPU/TPU型号如 A100/L4/V5E1、endpoint，或留空自动选）",
    )
    parser.add_argument(
        "--export-ssh-config",
        nargs="?",
        const="",
        default=None,
        metavar="SESSION",
        help="打印可直接粘贴至 ~/.ssh/config 的 VS Code Remote-SSH 配置块后退出（留空自动选中首个活跃 GPU 会话）",
    )
    parser.add_argument(
        "--ssh-forward-ports",
        default="",
        metavar="SPEC",
        help="配合 --export-ssh-config 解析端口转发规则（例如 '6006, 8888, 7860:7860'）",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="加载 profiles/ 下已保存的命名配置；显式传入的其他 CLI 参数将覆盖配置内对应项",
    )
    parser.add_argument(
        "--list-profiles",
        action="store_true",
        help="列出 profiles/ 下所有已保存的命名配置后退出",
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="运行被动环境健康自检（不触发 OAuth 或算力分配）后退出",
    )
    parser.add_argument(
        "--specs",
        action="store_true",
        help="输出 Colab 硬件规格与 CU/h 参考表后退出",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="以结构化 JSON 格式输出（适用于 --doctor / --specs / --list-profiles / 抢卡成功）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="检查当前时间窗口与已占会话，仅打印将执行的命令而不真正申请",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="仅执行一轮检测/申请后退出（便于调试）",
    )
    parser.add_argument(
        "--test-notify",
        action="store_true",
        help="立即触发一次成功通知测试后退出",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="启动桌面图形界面（Colab Auto GUI）",
    )
    return parser


def _parse_explicit_cli_dests(argv: Sequence[str] | None) -> set[str]:
    """Identify which argument dests were explicitly passed on the CLI."""
    probe_parser = build_parser()
    for action in probe_parser._actions:
        action.default = argparse.SUPPRESS
    probe_parser._defaults.clear()
    explicit_ns = probe_parser.parse_args(argv)
    return set(vars(explicit_ns).keys())


def _apply_profile_to_args(
    args: argparse.Namespace,
    profile: object,
    explicit_dests: set[str],
) -> None:
    """Populate `args` from a loaded `GrabberConfig` for flags not set explicitly."""

    def set_if_unset(dest: str, value: object) -> None:
        if dest not in explicit_dests:
            setattr(args, dest, value)

    selected = getattr(profile, "selected_accelerators", None)
    if isinstance(selected, Sequence) and not isinstance(selected, (str, bytes)) and selected:
        set_if_unset("gpus", ",".join(str(x) for x in selected))

    set_if_unset("interval", float(getattr(profile, "interval", DEFAULT_INTERVAL)))
    enable_windows = bool(getattr(profile, "enable_windows", True))
    windows_spec = str(getattr(profile, "windows_spec", "6-11,14-20"))
    set_if_unset("windows", windows_spec if enable_windows else "0-24")
    set_if_unset("session_prefix", str(getattr(profile, "session_prefix", "")).strip() or None)
    set_if_unset("high_mem", bool(getattr(profile, "high_mem", False)))

    assign_retries = int(getattr(profile, "assign_retries", 0))
    retry_backoff = float(getattr(profile, "retry_backoff", 10.0))
    set_if_unset("assign_retries", assign_retries)
    set_if_unset(
        "retry_backoff",
        retry_backoff if (assign_retries > 0 or retry_backoff != 10.0) else None,
    )
    set_if_unset("no_skip_occupied", not bool(getattr(profile, "skip_occupied", True)))
    set_if_unset("target_count", int(getattr(profile, "target_count", 1)))

    raw_req_timeout = str(getattr(profile, "request_timeout", "")).strip()
    if raw_req_timeout:
        try:
            set_if_unset("request_timeout", float(raw_req_timeout))
        except ValueError as exc:
            raise ValueError(f"命名配置中的 request_timeout 无效: {raw_req_timeout!r}") from exc
    else:
        set_if_unset("request_timeout", None)

    set_if_unset("subprocess_timeout", float(getattr(profile, "subprocess_timeout", 150.0)))
    set_if_unset("colab_bin", str(getattr(profile, "colab_bin", "colab")).strip() or "colab")
    set_if_unset("auth", str(getattr(profile, "auth_mode", "")).strip() or None)
    set_if_unset("config", str(getattr(profile, "config_path", "")).strip() or None)

    enable_webhook = bool(getattr(profile, "enable_webhook", False))
    webhook_url = str(getattr(profile, "webhook_url", "")).strip()
    telegram_chat_id = str(getattr(profile, "telegram_chat_id", "")).strip()
    set_if_unset("webhook", webhook_url if (enable_webhook and webhook_url) else None)
    set_if_unset("webhook_provider", str(getattr(profile, "webhook_provider", "auto")).strip() or "auto")
    set_if_unset(
        "telegram_chat_id",
        telegram_chat_id if (enable_webhook and telegram_chat_id) else None,
    )

    enable_notify_cmd = bool(getattr(profile, "enable_notify_cmd", False))
    notify_cmd = str(getattr(profile, "notify_cmd", "")).strip()
    set_if_unset("notify_cmd", notify_cmd if (enable_notify_cmd and notify_cmd) else None)
    set_if_unset(
        "notify_title",
        str(getattr(profile, "notify_title_template", "")).strip() or None,
    )

    set_if_unset("no_sound", not bool(getattr(profile, "sound", True)))
    set_if_unset("sound_mode", str(getattr(profile, "sound_mode", "chime")).strip() or "chime")
    set_if_unset("no_desktop_notify", not bool(getattr(profile, "desktop_notify", True)))
    set_if_unset("no_open_browser", not bool(getattr(profile, "open_browser", True)))
    set_if_unset("copy_url", bool(getattr(profile, "copy_url", False)))
    set_if_unset("notebook_url", str(getattr(profile, "notebook_url", "")).strip() or None)
    set_if_unset(
        "no_bind_notebook",
        not bool(getattr(profile, "bind_notebook_session", True)),
    )
    set_if_unset(
        "authuser",
        str(getattr(profile, "colab_authuser", "")).strip(),
    )

    # New extended fields
    set_if_unset("reuse_existing", bool(getattr(profile, "reuse_existing", False)))
    set_if_unset(
        "reconcile_retryable",
        bool(getattr(profile, "reconcile_on_retryable_error", False)),
    )
    set_if_unset("reconcile_delay", float(getattr(profile, "reconcile_delay_sec", 3.0)))
    set_if_unset("jitter", float(getattr(profile, "poll_jitter_sec", 0.0)))
    set_if_unset("allow_cpu_fallback", bool(getattr(profile, "allow_cpu_fallback", False)))
    set_if_unset("voice_notify", bool(getattr(profile, "voice_notify", False)))
    set_if_unset(
        "voice_text",
        str(getattr(profile, "voice_text_template", "")).strip() or None,
    )
    set_if_unset("warn_high_burn_rate", bool(getattr(profile, "warn_high_burn_rate", False)))
    set_if_unset("low_ccu_warn", float(getattr(profile, "low_ccu_warn_threshold", 10.0)))
    set_if_unset("mount_drive", bool(getattr(profile, "post_grab_mount_drive", False)))
    set_if_unset(
        "drive_mount_path",
        str(getattr(profile, "drive_mount_path", "/content/drive")).strip() or "/content/drive",
    )
    set_if_unset("post_install", str(getattr(profile, "post_grab_install_packages", "")).strip())
    set_if_unset("post_exec", str(getattr(profile, "post_grab_exec_script", "")).strip())
    set_if_unset("post_exec_timeout", float(getattr(profile, "post_grab_exec_timeout", 300.0)))

    set_if_unset("no_anti_flag", not bool(getattr(profile, "anti_flag_guard", True)))
    set_if_unset("inter_gpu_delay", float(getattr(profile, "inter_gpu_delay_sec", 2.5)))
    set_if_unset("no_adaptive_backoff", not bool(getattr(profile, "adaptive_backoff", True)))
    set_if_unset("max_backoff", float(getattr(profile, "max_backoff_sec", 300.0)))
    set_if_unset("gpu_cooldown", float(getattr(profile, "gpu_cooldown_sec", 300.0)))
    set_if_unset("max_attempts_per_hour", int(getattr(profile, "max_attempts_per_hour", 60)))
    set_if_unset("auto_run_notebook", bool(getattr(profile, "auto_run_notebook", False)))
    set_if_unset(
        "auto_run_mode",
        str(getattr(profile, "auto_run_mode", "kernel")).strip().lower() or "kernel",
    )
    set_if_unset(
        "auto_run_file",
        str(getattr(profile, "auto_run_notebook_path", "")).strip(),
    )
    set_if_unset("auto_run_timeout", float(getattr(profile, "auto_run_timeout", 300.0)))
    raw_cell_scope = getattr(profile, "auto_run_cell_scope", "all")
    cell_scope = (
        raw_cell_scope if isinstance(raw_cell_scope, str) else "all"
    ).strip().lower()
    raw_auto_run_cells = getattr(profile, "auto_run_cells", "")
    clean_auto_run_cells = (
        raw_auto_run_cells.strip() if isinstance(raw_auto_run_cells, str) else ""
    )
    set_if_unset(
        "auto_run_cells",
        clean_auto_run_cells if cell_scope == "selected" else "",
    )
    set_if_unset(
        "auto_run_continue_on_error",
        bool(getattr(profile, "auto_run_continue_on_error", False)),
    )
    set_if_unset(
        "auto_regrab",
        bool(getattr(profile, "auto_regrab_on_disconnect", False)),
    )


def _print_stdout_safe(text: str) -> None:
    if sys.stdout is not None:
        try:
            print(text, flush=True)
        except OSError:
            pass


def _print_stderr_safe(text: str) -> None:
    if sys.stderr is not None:
        try:
            print(text, file=sys.stderr, flush=True)
        except OSError:
            pass


def _call_profile_fn(fn: Callable[..., Any], *pos_args: Any, profiles_dir: object) -> Any:
    """Invoke a profile helper, forwarding `profiles_dir` when accepted."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*pos_args)
    params = sig.parameters.values()
    accepts_profiles_dir = "profiles_dir" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params
    )
    if accepts_profiles_dir and profiles_dir is not None:
        return fn(*pos_args, profiles_dir=profiles_dir)
    return fn(*pos_args)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.gui:
        from colab_auto_gui import launch_gui

        return launch_gui()

    if args.list_profiles:
        import colab_auto_config as cfg_mod

        profiles_dir = getattr(cfg_mod, "DEFAULT_PROFILES_DIR", None)
        profiles = _call_profile_fn(
            cfg_mod.list_saved_profiles, profiles_dir=profiles_dir
        )
        if args.json:
            payload = {
                "profiles_dir": str(profiles_dir or ""),
                "profiles": profiles,
                "count": len(profiles),
            }
            _print_stdout_safe(json.dumps(payload, ensure_ascii=False, indent=2))
        elif profiles:
            _print_stdout_safe(f"已保存配置 ({profiles_dir}):")
            for name in profiles:
                _print_stdout_safe(f"  - {name}")
        else:
            _print_stdout_safe(f"当前暂无已保存配置 ({profiles_dir})。")
        return 0

    if args.specs:
        import colab_auto_ops as ops

        if args.json:
            payload = {
                "specs": {k: asdict(v) for k, v in ops.HARDWARE_SPECS.items()},
                "note": "CU/h 与空载功耗阈值为公开经验参考值，实际计费以 Google Colab 官方为准",
            }
            _print_stdout_safe(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _print_stdout_safe(ops.format_hardware_specs_table())
        return 0

    if args.profile:
        import colab_auto_config as cfg_mod

        try:
            profiles_dir = getattr(cfg_mod, "DEFAULT_PROFILES_DIR", None)
            profile_cfg = _call_profile_fn(
                cfg_mod.load_named_profile,
                args.profile,
                profiles_dir=profiles_dir,
            )
            explicit_dests = _parse_explicit_cli_dests(argv)
            _apply_profile_to_args(args, profile_cfg, explicit_dests)
        except (FileNotFoundError, ValueError) as exc:
            _print_stderr_safe(f"加载配置 '{args.profile}' 失败：{exc}")
            return 1

    if args.doctor:
        import colab_auto_ops as ops

        report = ops.run_doctor(
            colab_bin=args.colab_bin,
            cli_config_path=args.config,
        )
        if args.json:
            _print_stdout_safe(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        else:
            _print_stdout_safe(ops.format_doctor_report(report))
        return 0 if report.ok else 1

    try:
        gpus = parse_gpus(args.gpus)
        windows = parse_windows(args.windows)
    except ValueError as exc:
        parser.error(str(exc))

    if args.interval <= 0:
        parser.error("--interval 必须大于 0")
    if args.subprocess_timeout <= 0:
        parser.error("--subprocess-timeout 必须大于 0")
    if args.request_timeout is not None and args.request_timeout <= 0:
        parser.error("--request-timeout 必须大于 0")
    if args.assign_retries < 0:
        parser.error("--assign-retries 不能小于 0")
    if args.retry_backoff is not None and args.retry_backoff < 0:
        parser.error("--retry-backoff 不能小于 0")
    if args.target_count < 1:
        parser.error("--target-count 必须大于等于 1")
    if args.reconcile_delay < 0:
        parser.error("--reconcile-delay 不能小于 0")
    if args.jitter < 0:
        parser.error("--jitter 不能小于 0")
    if args.low_ccu_warn < 0:
        parser.error("--low-ccu-warn 不能小于 0")
    if args.post_exec_timeout < 0:
        parser.error("--post-exec-timeout 不能小于 0")
    if not math.isfinite(args.inter_gpu_delay) or args.inter_gpu_delay < 0:
        parser.error("--inter-gpu-delay 不能小于 0")
    if not math.isfinite(args.max_backoff) or args.max_backoff < 0:
        parser.error("--max-backoff 不能小于 0")
    if not math.isfinite(args.gpu_cooldown) or args.gpu_cooldown < 0:
        parser.error("--gpu-cooldown 不能小于 0")
    if args.max_attempts_per_hour < 0:
        parser.error("--max-attempts-per-hour 不能小于 0")
    if not math.isfinite(args.auto_run_timeout) or args.auto_run_timeout < 0:
        parser.error("--auto-run-timeout 不能小于 0")
    raw_auto_run_cells = args.auto_run_cells if isinstance(args.auto_run_cells, str) else ""
    if raw_auto_run_cells.strip():
        import colab_auto_config as cfg_mod

        try:
            cfg_mod.parse_auto_run_cells_spec(raw_auto_run_cells)
        except ValueError as exc:
            err_msg = f"--auto-run-cells 参数无效：{exc}"
            log(err_msg, level="ERROR")
            _print_stderr_safe(err_msg)
            return 2
    if args.notebook_url:
        try:
            build_connect_url("validate", notebook_url=args.notebook_url)
        except ValueError as exc:
            parser.error(str(exc))
    clean_authuser = args.authuser.strip() if isinstance(args.authuser, str) else ""
    if clean_authuser and not clean_authuser.isdigit():
        parser.error("--authuser 必须为非负整数（如 0、1）")
    if isinstance(args.ssh_forward_ports, str) and args.ssh_forward_ports.strip():
        import colab_ssh_helper as ssh_helper

        try:
            ssh_helper.parse_forward_ports(args.ssh_forward_ports)
        except ValueError as exc:
            parser.error(str(exc))

    if args.test_notify:
        sample = GrabSuccess(
            gpu=gpus[0],
            session_name="test-session",
            endpoint="test-endpoint-001",
            url="https://colab.research.google.com/",
        )
        notify_success(
            sample,
            open_browser=False,
            desktop_notify=not args.no_desktop_notify,
            sound=not args.no_sound,
            sound_mode=args.sound_mode,
            voice_notify=args.voice_notify,
            voice_text_template=args.voice_text,
            webhook_url=args.webhook,
            webhook_provider=args.webhook_provider,
            telegram_chat_id=args.telegram_chat_id,
            notify_cmd=args.notify_cmd,
            notify_title_template=args.notify_title,
            copy_url=args.copy_url,
        )
        return 0

    global_opts = GlobalCliOptions(
        auth=args.auth,
        config=args.config,
        public_api=args.public_api,
    )

    if args.export_ssh_config is not None:
        return export_ssh_config_cli(
            session_target=args.export_ssh_config,
            forward_ports_spec=args.ssh_forward_ports,
            colab_bin=args.colab_bin,
            global_opts=global_opts,
            json_output=args.json,
        )

    if args.open_session is not None:
        return open_existing_session(
            target=args.open_session,
            gpus=gpus,
            colab_bin=args.colab_bin,
            global_opts=global_opts,
            notebook_url=args.notebook_url,
            colab_authuser=clean_authuser,
            open_browser=not args.no_open_browser,
        )

    try:
        return run_loop(
            gpus=gpus,
            interval=args.interval,
            windows=windows,
            colab_bin=args.colab_bin,
            global_opts=global_opts,
            session_prefix=args.session_prefix,
            high_mem=args.high_mem,
            assign_retries=args.assign_retries,
            retry_backoff=args.retry_backoff,
            skip_occupied=not args.no_skip_occupied,
            reuse_existing=args.reuse_existing,
            reconcile_on_retryable_error=args.reconcile_retryable,
            reconcile_delay_sec=args.reconcile_delay,
            poll_jitter_sec=args.jitter,
            allow_cpu_fallback=args.allow_cpu_fallback,
            target_count=args.target_count,
            request_timeout=args.request_timeout,
            subprocess_timeout=args.subprocess_timeout,
            open_browser=not args.no_open_browser,
            notebook_url=args.notebook_url,
            bind_notebook_session=not args.no_bind_notebook,
            colab_authuser=clean_authuser,
            desktop_notify=not args.no_desktop_notify,
            sound=not args.no_sound,
            sound_mode=args.sound_mode,
            voice_notify=args.voice_notify,
            voice_text_template=args.voice_text,
            warn_high_burn_rate=args.warn_high_burn_rate,
            low_ccu_warn_threshold=args.low_ccu_warn,
            post_grab_mount_drive=args.mount_drive,
            drive_mount_path=args.drive_mount_path,
            post_grab_install_packages=args.post_install,
            post_grab_exec_script=args.post_exec,
            post_grab_exec_timeout=args.post_exec_timeout,
            anti_flag_guard=not args.no_anti_flag,
            inter_gpu_delay_sec=args.inter_gpu_delay,
            adaptive_backoff=not args.no_adaptive_backoff,
            max_backoff_sec=args.max_backoff,
            gpu_cooldown_sec=args.gpu_cooldown,
            max_attempts_per_hour=args.max_attempts_per_hour,
            auto_run_notebook=args.auto_run_notebook,
            auto_run_mode=args.auto_run_mode,
            auto_run_notebook_path=args.auto_run_file,
            auto_run_timeout=args.auto_run_timeout,
            auto_run_continue_on_error=args.auto_run_continue_on_error,
            auto_run_cells=args.auto_run_cells,
            auto_regrab=args.auto_regrab,
            json_output=args.json,
            webhook_url=args.webhook,
            webhook_provider=args.webhook_provider,
            telegram_chat_id=args.telegram_chat_id,
            notify_cmd=args.notify_cmd,
            notify_title_template=args.notify_title,
            copy_url=args.copy_url,
            dry_run=args.dry_run,
            once=args.once,
        )
    except KeyboardInterrupt:
        log("收到中断信号 (Ctrl+C)，已停止抢卡。", level="WARN")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
