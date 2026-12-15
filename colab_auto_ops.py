"""Operational diagnostics, hardware specs, verified shutdown, telemetry, and idle guard for colab-auto.

Pure Python implementation built on top of `colab_gpu_grabber` helpers so CLI,
GUI, and automated tests share identical subprocess and logging conventions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping
import urllib.error
from urllib.parse import quote, urlsplit
import urllib.request

import colab_gpu_grabber as grabber
import colab_ssh_helper as ssh_helper


@dataclass(frozen=True)
class HardwareSpec:
    """Reference hardware specifications, idle power threshold, and CU burn rate."""

    key: str
    kind: str
    vram_gb: int
    tdp_watts: int
    idle_watts_threshold: float
    est_cu_per_hour: float
    recommended_precision: str
    notes: str


HARDWARE_SPECS: dict[str, HardwareSpec] = {
    "T4": HardwareSpec(
        key="T4",
        kind="GPU",
        vram_gb=16,
        tdp_watts=70,
        idle_watts_threshold=28.0,
        est_cu_per_hour=1.19,
        recommended_precision="INT8 / FP16",
        notes="Turing 入门级 GPU，适合常规推理与轻量微调",
    ),
    "L4": HardwareSpec(
        key="L4",
        kind="GPU",
        vram_gb=24,
        tdp_watts=72,
        idle_watts_threshold=28.0,
        est_cu_per_hour=1.71,
        recommended_precision="FP8 / INT8",
        notes="Ada 高能效主力卡，性价比较高",
    ),
    "A100": HardwareSpec(
        key="A100",
        kind="GPU",
        vram_gb=80,
        tdp_watts=400,
        idle_watts_threshold=75.0,
        est_cu_per_hour=8.71,
        recommended_precision="BF16 / INT8",
        notes="Ampere 80GB 大显存计算卡，适合大模型训练与微调",
    ),
    "G4": HardwareSpec(
        key="G4",
        kind="GPU",
        vram_gb=96,
        tdp_watts=600,
        idle_watts_threshold=75.0,
        est_cu_per_hour=10.05,
        recommended_precision="NVFP4 / FP8 / INT8",
        notes="96GB 超大显存新一代 GPU，适合大参数量模型",
    ),
    "H100": HardwareSpec(
        key="H100",
        kind="GPU",
        vram_gb=80,
        tdp_watts=700,
        idle_watts_threshold=75.0,
        est_cu_per_hour=18.05,
        recommended_precision="FP8 / INT8 / BF16",
        notes="Hopper 80GB 旗舰加速卡，极高吞吐与极高 CU 消耗",
    ),
    "V5E1": HardwareSpec(
        key="V5E1",
        kind="TPU",
        vram_gb=0,
        tdp_watts=0,
        idle_watts_threshold=0.0,
        est_cu_per_hour=3.09,
        recommended_precision="BF16",
        notes="Cloud TPU v5e-1，无 nvidia-smi 功耗读数",
    ),
    "V6E1": HardwareSpec(
        key="V6E1",
        kind="TPU",
        vram_gb=0,
        tdp_watts=0,
        idle_watts_threshold=0.0,
        est_cu_per_hour=5.09,
        recommended_precision="BF16",
        notes="Cloud TPU v6e-1，无 nvidia-smi 功耗读数",
    ),
    "CPU": HardwareSpec(
        key="CPU",
        kind="CPU",
        vram_gb=0,
        tdp_watts=0,
        idle_watts_threshold=0.0,
        est_cu_per_hour=0.08,
        recommended_precision="-",
        notes="标准 CPU 运行时",
    ),
    "CPU-HIGH": HardwareSpec(
        key="CPU-HIGH",
        kind="CPU",
        vram_gb=0,
        tdp_watts=0,
        idle_watts_threshold=0.0,
        est_cu_per_hour=0.26,
        recommended_precision="-",
        notes="高内存 (High-RAM) CPU 运行时",
    ),
}

_HARDWARE_ALIASES: dict[str, str] = {
    "TPU-V5E1": "V5E1",
    "TPU_V5E1": "V5E1",
    "TPUV5E1": "V5E1",
    "V5E-1": "V5E1",
    "TPU-V6E1": "V6E1",
    "TPU_V6E1": "V6E1",
    "TPUV6E1": "V6E1",
    "V6E-1": "V6E1",
    "CPU_HIGH": "CPU-HIGH",
    "CPUHIGH": "CPU-HIGH",
    "CPU-HIGH-MEM": "CPU-HIGH",
    "NONE": "CPU",
}

_PROXY_ENV_KEYS: tuple[str, ...] = (
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
)

_CCU_LABELED_RE = re.compile(
    r"(?:current\s+balance|paid\s+compute\s+units\s+balance|"
    r"compute\s+units(?:\s+(?:remaining|balance))?|ccu(?:\s+balance)?|"
    r"balance|剩余\s*(?:算力|计算单元|ccu|cu))\s*[:：=]\s*"
    r"([+-]?\d[\d,]*(?:\.\d+)?)",
    re.IGNORECASE,
)
_CCU_SUFFIX_RE = re.compile(
    r"([+-]?\d[\d,]*(?:\.\d+)?)\s*(?:compute\s+units|ccu)\b",
    re.IGNORECASE,
)
_KERNEL_STATUS_RE = re.compile(r"\bStatus:\s*([A-Za-z0-9_-]+)", re.IGNORECASE)
_NVIDIA_NA_TOKENS = frozenset({"", "N/A", "[N/A]", "[NOT SUPPORTED]", "NOT SUPPORTED", "NONE", "-"})
_NVIDIA_UNIT_SUFFIX_RE = re.compile(r"\s*(?:%|W|MiB|MB|°C|C)\s*$", re.IGNORECASE)
_DEFAULT_IDLE_GPU_WATTS = 30.0


def get_hardware_spec(hardware: str) -> HardwareSpec | None:
    """Look up a `HardwareSpec` case-insensitively with common hardware normalization."""
    if not isinstance(hardware, str):
        return None
    clean = hardware.strip().upper()
    if not clean:
        return None

    if clean in HARDWARE_SPECS:
        return HARDWARE_SPECS[clean]

    compact = re.sub(r"\s+", "-", clean)
    if compact in HARDWARE_SPECS:
        return HARDWARE_SPECS[compact]
    if compact in _HARDWARE_ALIASES:
        return HARDWARE_SPECS[_HARDWARE_ALIASES[compact]]

    no_prefix = re.sub(r"^(?:NVIDIA|TESLA|GOOGLE|CLOUD|TPU)[\s_-]+", "", clean)
    no_prefix_compact = re.sub(r"[\s_]+", "-", no_prefix)
    if no_prefix_compact in HARDWARE_SPECS:
        return HARDWARE_SPECS[no_prefix_compact]
    if no_prefix_compact in _HARDWARE_ALIASES:
        return HARDWARE_SPECS[_HARDWARE_ALIASES[no_prefix_compact]]

    if "CPU" in clean:
        return HARDWARE_SPECS["CPU-HIGH" if "HIGH" in clean else "CPU"]

    tokens = [tok for tok in re.split(r"[\s,/_-]+", clean) if tok]
    for tok in tokens:
        if tok in HARDWARE_SPECS:
            return HARDWARE_SPECS[tok]
    if "V5E" in clean and "1" in clean:
        return HARDWARE_SPECS["V5E1"]
    if "V6E" in clean and "1" in clean:
        return HARDWARE_SPECS["V6E1"]
    return None


def default_idle_watts_for(hardware: str) -> float:
    """Return the idle power threshold in Watts for `hardware`."""
    spec = get_hardware_spec(hardware)
    if spec is not None:
        return spec.idle_watts_threshold
    upper = hardware.strip().upper() if isinstance(hardware, str) else ""
    if "CPU" in upper or "TPU" in upper or upper == "NONE" or upper.startswith(("V5", "V6")):
        return 0.0
    return _DEFAULT_IDLE_GPU_WATTS


def _display_width(text: str) -> int:
    """Estimate terminal column width for CJK/ASCII alignment."""
    width = 0
    for ch in text:
        width += 2 if ord(ch) > 127 else 1
    return width


def _pad_cell(text: str, target_width: int) -> str:
    return text + " " * max(0, target_width - _display_width(text))


def format_hardware_specs_table() -> str:
    """Format `HARDWARE_SPECS` as an aligned plain-text reference table."""
    headers = ("型号", "类型", "显存", "TDP", "空载阈值", "参考速率", "推荐精度", "说明")
    rows: list[tuple[str, ...]] = []
    for spec in HARDWARE_SPECS.values():
        vram = f"{spec.vram_gb} GB" if spec.vram_gb > 0 else "-"
        tdp = f"{spec.tdp_watts} W" if spec.tdp_watts > 0 else "-"
        idle = f"{spec.idle_watts_threshold:.1f} W" if spec.idle_watts_threshold > 0 else "-"
        rate = f"{spec.est_cu_per_hour:.2f} CU/h"
        rows.append(
            (
                spec.key,
                spec.kind,
                vram,
                tdp,
                idle,
                rate,
                spec.recommended_precision,
                spec.notes,
            )
        )

    widths = [_display_width(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], _display_width(cell))

    def render_row(values: tuple[str, ...]) -> str:
        return " | ".join(
            _pad_cell(val, widths[idx]) if idx < len(values) - 1 else val
            for idx, val in enumerate(values)
        )

    separator = "-+-".join("-" * w for w in widths)
    lines = [render_row(headers), separator]
    lines.extend(render_row(row) for row in rows)
    lines.append("")
    lines.append("注：CU/h 与空载功耗阈值为公开经验参考值，实际计费以 Google Colab 官方为准。")
    return "\n".join(lines)


def parse_ccu_balance(usage_text: str) -> float | None:
    """Extract remaining Compute Units (CCU) balance from `colab usage` output."""
    if not isinstance(usage_text, str) or not usage_text.strip():
        return None
    for pattern in (_CCU_LABELED_RE, _CCU_SUFFIX_RE):
        match = pattern.search(usage_text)
        if not match:
            continue
        raw_num = match.group(1).replace(",", "")
        try:
            value = float(raw_num)
        except ValueError:
            continue
        if math.isfinite(value):
            return value
    return None


@dataclass(frozen=True)
class DoctorCheckItem:
    """Single passive diagnostic check result."""

    name: str
    status: str  # "ok" | "warn" | "error"
    detail: str


@dataclass(frozen=True)
class DoctorReport:
    """Aggregated environment self-check report."""

    ok: bool
    items: list[DoctorCheckItem]
    summary: str

    def to_dict(self) -> dict[str, object]:
        """Serialize report into a JSON-compatible dictionary."""
        return {
            "ok": self.ok,
            "summary": self.summary,
            "items": [
                {"name": item.name, "status": item.status, "detail": item.detail}
                for item in self.items
            ],
        }


_OPS_OUTPUT_TAIL_CHARS = 16384
_OPS_MAX_OUTPUT_CHARS = 200_000
_CLI_STATE_LOCK = threading.Lock()


def _tail_text(text: str | None, limit: int = _OPS_OUTPUT_TAIL_CHARS) -> str:
    """Keep only the tail of subprocess output so long-running logs stay bounded in memory."""
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[-limit:]


def _close_cli_state_client(state_obj: object) -> None:
    """Close any underlying HTTP session on a cached `colab_cli` client before replacing it."""
    client = getattr(state_obj, "_client", None)
    if client is None:
        return
    sess = getattr(client, "session", None)
    close_fn = getattr(sess, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def _exec_ops_command(
    cmd: list[str] | tuple[str, ...],
    *,
    env: Mapping[str, str],
    timeout: float | None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    input_text: str | None = None,
    stop_event: threading.Event | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run an ops CLI subprocess via `run_subprocess_managed` (real) or mock `runner`."""
    if runner is subprocess.run:
        import colab_grab_guard as guard_mod

        return guard_mod.run_subprocess_managed(
            list(cmd),
            env=env,
            timeout=timeout,
            input_text=input_text,
            creationflags=grabber._subprocess_creationflags(runner),
            max_output_chars=_OPS_MAX_OUTPUT_CHARS,
            stop_event=stop_event,
        )
    if input_text is not None:
        return runner(cmd, **_runner_kwargs_with_input(env, timeout, runner, input_text))
    return runner(cmd, **_runner_kwargs(env, timeout, runner))


def _runner_kwargs(
    env: Mapping[str, str],
    timeout: float | None,
    runner: object,
) -> dict[str, object]:
    """Build subprocess kwargs matching `colab_gpu_grabber.py` no-window rules."""
    kwargs: dict[str, object] = {
        "env": dict(env),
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
    return kwargs


def _runner_kwargs_with_input(
    env: Mapping[str, str],
    timeout: float | None,
    runner: object,
    input_text: str,
) -> dict[str, object]:
    """Build subprocess kwargs for commands reading code from stdin (`colab exec`)."""
    kwargs: dict[str, object] = {
        "env": dict(env),
        "input": input_text,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    flags = grabber._subprocess_creationflags(runner)
    if flags:
        kwargs["creationflags"] = flags
    return kwargs


def _sanitize_proxy_url(raw_url: str) -> str:
    """Redact any embedded user:password or token from a proxy URL."""
    clean = raw_url.strip()
    if not clean:
        return ""
    if "://" in clean:
        try:
            parts = urlsplit(clean)
        except ValueError:
            return re.sub(r"^([A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@", r"\1***@", clean)
        netloc = parts.netloc
        if "@" in netloc or parts.username is not None or parts.password is not None:
            _, _, host_port = netloc.rpartition("@")
            return f"{parts.scheme}://***@{host_port}"
        return f"{parts.scheme}://{netloc}" if netloc else clean
    if "@" in clean:
        _, _, host_port = clean.rpartition("@")
        return f"***@{host_port}"
    return clean


def _check_python_runtime() -> DoctorCheckItem:
    ver = platform.python_version()
    status = "ok" if sys.version_info >= (3, 12) else "warn"
    note = "" if status == "ok" else "（建议 Python >= 3.12）"
    return DoctorCheckItem(
        name="python",
        status=status,
        detail=f"Python {ver} ({sys.executable}){note}",
    )


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ValueError, ImportError):
        return False


def _check_platform_capabilities() -> DoctorCheckItem:
    os_desc = platform.platform()
    has_tk = _module_available("tkinter") and _module_available("_tkinter")
    if sys.platform == "win32":
        ps_exe = shutil.which("powershell.exe")
        win_root = Path(os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows")
        winmd = win_root / "System32" / "WinMetadata" / "Windows.UI.winmd"
        has_winrt = bool(ps_exe) and winmd.is_file()
        speech_gac = win_root / "Microsoft.NET" / "assembly" / "GAC_MSIL" / "System.Speech"
        has_tts = bool(ps_exe) and (
            any(speech_gac.glob("*/System.Speech.dll"))
            or (win_root / "Microsoft.NET" / "Framework64" / "v4.0.30319").is_dir()
        )
        has_winsound = _module_available("winsound")
        status = "ok" if (has_tk and ps_exe) else "warn"
        detail = (
            f"OS={os_desc} | tkinter={'可用' if has_tk else '缺失'} | "
            f"WinRT Toast={'可用' if has_winrt else '不可用'} | "
            f"System.Speech TTS={'可用' if has_tts else '不可用'} | "
            f"winsound={'可用' if has_winsound else '不可用'}"
        )
        return DoctorCheckItem(name="platform", status=status, detail=detail)

    if sys.platform == "darwin":
        extra = f"osascript={'可用' if shutil.which('osascript') else '缺失'}, say={'可用' if shutil.which('say') else '缺失'}"
    else:
        extra = f"notify-send={'可用' if shutil.which('notify-send') else '缺失'}"
    status = "ok" if has_tk else "warn"
    return DoctorCheckItem(
        name="platform",
        status=status,
        detail=f"OS={os_desc} | tkinter={'可用' if has_tk else '缺失'} | {extra}",
    )


def _check_colab_cli(
    colab_bin: str,
    env: Mapping[str, str],
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> DoctorCheckItem:
    resolved = grabber.resolve_colab_bin(colab_bin)
    if resolved is None:
        return DoctorCheckItem(
            name="colab_cli",
            status="error",
            detail=f"未找到可执行文件 {colab_bin!r}，请运行 uv sync 或安装 google-colab-cli",
        )
    try:
        proc = _exec_ops_command([resolved, "version"], env=env, timeout=10.0, runner=runner)
    except subprocess.TimeoutExpired:
        return DoctorCheckItem(
            name="colab_cli",
            status="error",
            detail=f"执行 {resolved} version 超时 (10s)",
        )
    except OSError as exc:
        return DoctorCheckItem(
            name="colab_cli",
            status="error",
            detail=f"启动 {resolved} version 失败: {exc}",
        )

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return DoctorCheckItem(
            name="colab_cli",
            status="error",
            detail=f"{resolved} version 退出码 {proc.returncode}: {grabber._summarize_output(stdout, stderr)}",
        )
    ver_line = stdout.splitlines()[0].strip() if stdout else (stderr or "已安装")
    return DoctorCheckItem(
        name="colab_cli",
        status="ok",
        detail=f"{resolved} ({ver_line})",
    )


def _check_sessions_file(cli_config_path: str | None) -> DoctorCheckItem:
    raw = str(cli_config_path).strip() if cli_config_path else ""
    target = Path(raw or "~/.config/colab-cli/sessions.json").expanduser()
    if not target.exists():
        return DoctorCheckItem(
            name="sessions_file",
            status="warn",
            detail=f"本地会话状态文件不存在（未创建会话属正常）: {target}",
        )
    if not target.is_file():
        return DoctorCheckItem(
            name="sessions_file",
            status="error",
            detail=f"会话状态路径不是文件: {target}",
        )
    try:
        content = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return DoctorCheckItem(
            name="sessions_file",
            status="warn",
            detail=f"读取会话状态文件失败: {target} ({exc})",
        )
    if not content.strip():
        return DoctorCheckItem(
            name="sessions_file",
            status="ok",
            detail=f"文件存在且为空（0 条本地会话）: {target}",
        )
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        return DoctorCheckItem(
            name="sessions_file",
            status="warn",
            detail=f"会话状态文件 JSON 损坏: {target} ({exc})",
        )
    if not isinstance(parsed, dict):
        return DoctorCheckItem(
            name="sessions_file",
            status="warn",
            detail=f"会话状态文件根节点非 JSON 对象: {target}",
        )
    return DoctorCheckItem(
        name="sessions_file",
        status="ok",
        detail=f"有效（{len(parsed)} 条本地会话记录）: {target}",
    )


def _check_config_and_profiles(
    config_path: Path | str | None,
    profiles_dir: Path | str | None,
) -> DoctorCheckItem:
    base_dir = Path(__file__).resolve().parent
    cfg_path = Path(config_path) if config_path is not None else base_dir / "colab_auto_config.json"
    prof_dir = Path(profiles_dir) if profiles_dir is not None else base_dir / "profiles"

    status = "ok"
    parts: list[str] = []

    if not cfg_path.exists():
        parts.append(f"配置文件未创建（将使用默认配置）: {cfg_path}")
    elif not cfg_path.is_file():
        status = "error"
        parts.append(f"配置路径不是文件: {cfg_path}")
    else:
        try:
            raw_text = cfg_path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            status = "error"
            parts.append(f"配置文件损坏: {cfg_path} ({exc})")
        else:
            if not isinstance(parsed, dict):
                status = "error"
                parts.append(f"配置文件根节点非 JSON 对象: {cfg_path}")
            else:
                validation_note = "配置文件 JSON 正常"
                try:
                    import colab_auto_config as cfg_mod

                    cfg_obj = cfg_mod.config_from_dict(parsed)
                    errors = cfg_mod.validate_config(cfg_obj)
                    if errors:
                        status = "warn"
                        validation_note = f"配置校验存在警告 ({'; '.join(errors[:3])})"
                except Exception:
                    pass
                parts.append(f"{validation_note}: {cfg_path}")

    if not prof_dir.exists():
        parts.append(f"命名配置目录未创建 (0 个配置): {prof_dir}")
    elif not prof_dir.is_dir():
        status = "error"
        parts.append(f"命名配置路径不是目录: {prof_dir}")
    else:
        json_files = [
            p
            for p in prof_dir.iterdir()
            if p.is_file() and p.suffix.lower() == ".json" and not p.name.startswith(".")
        ]
        parts.append(f"命名配置目录包含 {len(json_files)} 个方案: {prof_dir}")

    return DoctorCheckItem(name="config_profiles", status=status, detail=" | ".join(parts))


def _check_proxy_env(env: Mapping[str, str]) -> DoctorCheckItem:
    entries: list[str] = []
    for key in _PROXY_ENV_KEYS:
        val = env.get(key)
        if val and val.strip():
            entries.append(f"{key}={_sanitize_proxy_url(val)}")
    if not entries:
        return DoctorCheckItem(
            name="proxy_env",
            status="ok",
            detail="未检测到代理环境变量 (HTTP_PROXY/HTTPS_PROXY/ALL_PROXY)",
        )
    return DoctorCheckItem(
        name="proxy_env",
        status="ok",
        detail="代理配置(已脱敏): " + ", ".join(entries),
    )


def _check_ssh_prereqs() -> DoctorCheckItem:
    """Read-only check of local OpenSSH binaries and supported public keys."""
    prereq = ssh_helper.check_ssh_prerequisites()
    if prereq.ready:
        return DoctorCheckItem(name="ssh_prereqs", status="ok", detail=prereq.summary)
    detail = f"{prereq.summary} | 解决办法：{prereq.remediation}" if prereq.remediation else prereq.summary
    return DoctorCheckItem(name="ssh_prereqs", status="warn", detail=detail)


def run_doctor(
    *,
    colab_bin: str = "colab",
    config_path: Path | str | None = None,
    profiles_dir: Path | str | None = None,
    cli_config_path: str | None = None,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> DoctorReport:
    """Run passive local environment diagnostics without OAuth, allocation, or network calls."""
    effective_env = os.environ if env is None else env
    items = [
        _check_python_runtime(),
        _check_platform_capabilities(),
        _check_colab_cli(colab_bin, effective_env, runner),
        _check_sessions_file(cli_config_path),
        _check_config_and_profiles(config_path, profiles_dir),
        _check_proxy_env(effective_env),
        _check_ssh_prereqs(),
    ]
    err_count = sum(1 for item in items if item.status == "error")
    warn_count = sum(1 for item in items if item.status == "warn")
    ok_count = sum(1 for item in items if item.status == "ok")
    ok = err_count == 0
    summary = f"环境自检{'通过' if ok else '未通过'}：{ok_count} 正常，{warn_count} 警告，{err_count} 错误"
    return DoctorReport(ok=ok, items=items, summary=summary)


def format_doctor_report(report: DoctorReport) -> str:
    """Render a `DoctorReport` into a human-readable multi-line diagnostic report."""
    tag_map = {"ok": "[OK]", "warn": "[WARN]", "error": "[ERROR]"}
    lines = ["=== colab-auto 环境自检 (Doctor) ==="]
    for item in report.items:
        tag = tag_map.get(item.status, f"[{item.status.upper()}]")
        lines.append(f"{tag:<7} {item.name}: {item.detail}")
    lines.append(f"结果: {report.summary}")
    return "\n".join(lines)


def unassign_endpoint_directly(
    endpoint: str,
    global_opts: grabber.GlobalCliOptions | None = None,
) -> tuple[bool, str]:
    """Unassign a server endpoint directly via colab-cli client (useful for orphan `[?]` sessions)."""
    clean_ep = endpoint.strip() if isinstance(endpoint, str) else ""
    if not clean_ep:
        return False, "Endpoint 不能为空"
    try:
        from colab_cli.auth import AuthProvider
        from colab_cli.common import state

        with _CLI_STATE_LOCK:
            if global_opts is not None:
                if global_opts.config:
                    if state.config_path != global_opts.config:
                        state._store = None
                        state._sessions = None
                    state.config_path = global_opts.config
                if global_opts.auth:
                    provider = AuthProvider(global_opts.auth.lower())
                    if state.auth_provider != provider:
                        _close_cli_state_client(state)
                        state._client = None
                    state.auth_provider = provider

            state.client.unassign(clean_ep)
        return True, f"已直接解绑 Endpoint {clean_ep}"
    except (Exception, SystemExit) as exc:
        return False, f"直接解绑失败: {exc}"


def verified_stop_session(
    colab_bin: str,
    *,
    session_name: str | None,
    endpoint: str | None,
    env: Mapping[str, str],
    global_opts: grabber.GlobalCliOptions | None = None,
    verify_on_server: bool = True,
    allow_orphan_unassign: bool = True,
    verify_delay: float = 1.5,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    unassign_fn: Callable[[str, grabber.GlobalCliOptions | None], tuple[bool, str]] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> tuple[bool, str]:
    """Stop a session (with orphan unassign fallback) and verify server-side release."""
    clean_name = session_name.strip() if isinstance(session_name, str) else ""
    clean_ep = endpoint.strip() if isinstance(endpoint, str) else ""
    do_unassign = unassign_fn or unassign_endpoint_directly

    if clean_name and clean_name != "?":
        stop_ok, stop_detail = grabber.stop_session(
            colab_bin,
            clean_name,
            env,
            global_opts,
            runner=runner,
        )
        if stop_ok:
            detail = stop_detail or f"已停止会话 {clean_name}"
        elif allow_orphan_unassign and clean_ep:
            u_ok, u_detail = do_unassign(clean_ep, global_opts)
            if not u_ok:
                return False, f"{stop_detail}；{u_detail}"
            detail = u_detail
        else:
            return False, stop_detail
    else:
        if allow_orphan_unassign and clean_ep:
            u_ok, u_detail = do_unassign(clean_ep, global_opts)
            if not u_ok:
                return False, u_detail
            detail = u_detail
        else:
            return False, "该会话为孤儿会话 ([?])，未启用直接解绑或缺少 Endpoint"

    if verify_on_server and clean_ep:
        if verify_delay > 0:
            if sleep_fn is not None:
                sleep_fn(verify_delay)
            elif runner is subprocess.run:
                time.sleep(verify_delay)

        fetch_ok, sessions, fetch_err = grabber.fetch_active_sessions(
            colab_bin,
            env,
            global_opts,
            runner=runner,
        )
        if not fetch_ok:
            return False, f"停止命令已发送，但云端核验失败：{fetch_err}"
        if any(s.endpoint == clean_ep for s in sessions):
            return (
                False,
                f"云端核验失败：Endpoint {clean_ep} 仍处于活跃状态，请再次停止或检查 Colab 控制台",
            )
        return True, f"{detail}（已向云端核验释放）"

    return True, detail


_EXEC_PROBE_CODE = "print('COLAB_AUTO_PROBE_OK')\n"
_EXEC_NVIDIA_SMI_CODE = (
    "def _colab_auto_smi():\n"
    "    import subprocess as _sp\n"
    "    try:\n"
    "        _res = _sp.run(\n"
    "            ['nvidia-smi', '--query-gpu=name,power.draw,utilization.gpu,memory.used,memory.total,temperature.gpu', "
    "'--format=csv,noheader,nounits'],\n"
    "            capture_output=True, text=True\n"
    "        )\n"
    "        if _res.stdout:\n"
    "            print(_res.stdout, end='')\n"
    "        if _res.stderr:\n"
    "            print(_res.stderr, end='')\n"
    "        if _res.returncode != 0:\n"
    "            print(f'__COLAB_EXEC_RC__:{_res.returncode}')\n"
    "    except FileNotFoundError:\n"
    "        print('NVIDIA-SMI not found (no GPU / CPU or TPU runtime)')\n"
    "    except Exception as _exc:\n"
    "        print(f'NVIDIA-SMI error: {_exc}')\n"
    "_colab_auto_smi()\n"
    "del _colab_auto_smi\n"
)

KERNEL_BUSY_MARKER = "KERNEL_BUSY"


def _is_kernel_busy_detail(detail: str) -> bool:
    return isinstance(detail, str) and KERNEL_BUSY_MARKER in detail


def _redact_proxy_token(text: str, proxy_token: str) -> str:
    if not text:
        return ""
    if proxy_token and proxy_token in text:
        return text.replace(proxy_token, "<REDACTED>")
    return text


_SSH_OPS_LOCK = threading.Lock()
_SSH_COOLDOWN_MAX_SESSIONS = 64
_SSH_COOLDOWN_STREAK_THRESHOLD = 2
_SSH_COOLDOWN_SECONDS = 180.0
_SSH_COOLDOWN_LOCK = threading.Lock()
_SSH_FAIL_STREAK: dict[str, int] = {}
_SSH_SKIP_UNTIL: dict[str, float] = {}


def reset_ssh_telemetry_cooldown(session_name: str | None = None) -> None:
    """Clear SSH telemetry failure streak / cooldown (all sessions or a specific session)."""
    with _SSH_COOLDOWN_LOCK:
        if session_name is None:
            _SSH_FAIL_STREAK.clear()
            _SSH_SKIP_UNTIL.clear()
            return
        key = session_name.strip() if isinstance(session_name, str) else ""
        if key:
            _SSH_FAIL_STREAK.pop(key, None)
            _SSH_SKIP_UNTIL.pop(key, None)


def _is_ssh_telemetry_in_cooldown(session_name: str) -> bool:
    now_ts = time.monotonic()
    with _SSH_COOLDOWN_LOCK:
        skip_until = _SSH_SKIP_UNTIL.get(session_name, 0.0)
        if skip_until <= 0.0:
            return False
        if now_ts < skip_until:
            return True
        _SSH_SKIP_UNTIL.pop(session_name, None)
        return False


def _record_ssh_telemetry_success(session_name: str) -> None:
    with _SSH_COOLDOWN_LOCK:
        _SSH_FAIL_STREAK.pop(session_name, None)
        _SSH_SKIP_UNTIL.pop(session_name, None)


def _record_ssh_telemetry_failure(session_name: str) -> None:
    now_ts = time.monotonic()
    with _SSH_COOLDOWN_LOCK:
        streak = _SSH_FAIL_STREAK.pop(session_name, 0) + 1
        _SSH_FAIL_STREAK[session_name] = streak
        while len(_SSH_FAIL_STREAK) > _SSH_COOLDOWN_MAX_SESSIONS:
            oldest_key = next(iter(_SSH_FAIL_STREAK))
            _SSH_FAIL_STREAK.pop(oldest_key, None)
            _SSH_SKIP_UNTIL.pop(oldest_key, None)
        if streak >= _SSH_COOLDOWN_STREAK_THRESHOLD:
            _SSH_SKIP_UNTIL.pop(session_name, None)
            _SSH_SKIP_UNTIL[session_name] = now_ts + _SSH_COOLDOWN_SECONDS
            while len(_SSH_SKIP_UNTIL) > _SSH_COOLDOWN_MAX_SESSIONS:
                oldest_key = next(iter(_SSH_SKIP_UNTIL))
                _SSH_SKIP_UNTIL.pop(oldest_key, None)


def _acquire_ssh_lock(
    stop_event: threading.Event | None = None,
    max_wait: float = 25.0,
) -> bool:
    """Serialize `colab ssh` invocations across background threads."""
    deadline = time.monotonic() + max(0.1, float(max_wait))
    while True:
        if stop_event is not None and stop_event.is_set():
            return False
        if _SSH_OPS_LOCK.acquire(timeout=0.1):
            if stop_event is not None and stop_event.is_set():
                _SSH_OPS_LOCK.release()
                return False
            return True
        if time.monotonic() >= deadline:
            return False


def _parse_iso_expiry_utc(raw_value: object) -> datetime | None:
    if not isinstance(raw_value, str):
        return None
    text = raw_value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _read_local_session_proxy_info_with_expiry(
    session_name: str,
    cli_config_path: str | None = None,
    *,
    retry_attempts: int = 3,
    retry_delay: float = 0.08,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[str, str, str | None, datetime | None] | None:
    """Read `(proxy_url, proxy_token, kernel_id, expires_at)` for `session_name` from colab-cli store."""
    target = session_name.strip() if isinstance(session_name, str) else ""
    if not target or target == "?":
        return None
    raw_path = (
        cli_config_path.strip()
        if isinstance(cli_config_path, str) and cli_config_path.strip()
        else "~/.config/colab-cli/sessions.json"
    )
    cfg_file = Path(raw_path).expanduser()
    if not cfg_file.is_file():
        return None
    attempts = max(1, int(retry_attempts))
    parsed: object = None
    for idx in range(attempts):
        try:
            parsed = json.loads(cfg_file.read_text(encoding="utf-8"))
            break
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            if idx + 1 >= attempts:
                return None
            if retry_delay > 0:
                sleep_fn(retry_delay)
    if not isinstance(parsed, Mapping):
        return None
    entry = parsed.get(target)
    if not isinstance(entry, Mapping):
        return None
    proxy_url = str(entry.get("url") or "").strip()
    proxy_token = str(entry.get("token") or "").strip()
    if not proxy_url or not proxy_token:
        return None
    raw_kid = entry.get("kernel_id")
    kernel_id = str(raw_kid).strip() if isinstance(raw_kid, str) and raw_kid.strip() else None
    expires_at = _parse_iso_expiry_utc(entry.get("token_expires_at"))
    return proxy_url, proxy_token, kernel_id, expires_at


def _read_local_session_proxy_info(
    session_name: str,
    cli_config_path: str | None = None,
    *,
    retry_attempts: int = 3,
    retry_delay: float = 0.08,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[str, str, str | None] | None:
    """Read `(proxy_url, proxy_token, kernel_id)` for `session_name` from colab-cli store."""
    info = _read_local_session_proxy_info_with_expiry(
        session_name,
        cli_config_path,
        retry_attempts=retry_attempts,
        retry_delay=retry_delay,
        sleep_fn=sleep_fn,
    )
    if info is None:
        return None
    proxy_url, proxy_token, kernel_id, _expires_at = info
    return proxy_url, proxy_token, kernel_id


def _strip_json_xssi_prefix(text: str) -> str:
    stripped = text.lstrip()
    if stripped.startswith(")]}'"):
        _prefix, _sep, rest = stripped.partition("\n")
        return rest
    return text


def _probe_runtime_proxy_kernels(
    proxy_url: str,
    proxy_token: str,
    *,
    kernel_id: str | None = None,
    timeout: float = 12.0,
    ping_sessions: bool = False,
    retries: int = 1,
    retry_delay: float = 0.25,
    stop_event: threading.Event | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    urlopen_fn: Callable[..., Any] | None = None,
) -> tuple[bool, str, str]:
    """Query Colab runtime proxy `/api/kernels` (and optional `/api/sessions`) without queuing code."""
    base = proxy_url.strip().rstrip("/")
    if not base or not proxy_token:
        return False, "ERROR", "缺少运行时代理地址或令牌"

    eff_timeout = max(1.0, float(timeout))
    req_open = urllib.request.urlopen if urlopen_fn is None else urlopen_fn
    headers = {
        "X-Colab-Runtime-Proxy-Token": proxy_token,
        "X-Colab-Client-Agent": "colab-cli",
        "Accept": "application/json",
    }

    max_attempts = 1 + max(0, int(retries))
    kernels: object = None
    for attempt in range(max_attempts):
        if stop_event is not None and stop_event.is_set():
            return False, "ERROR", "代理探针已取消"
        req = urllib.request.Request(f"{base}/api/kernels", headers=headers, method="GET")
        retryable = False
        err_result: tuple[bool, str, str] | None = None
        try:
            with req_open(req, timeout=eff_timeout) as resp:
                raw = resp.read()
                text = (
                    raw.decode("utf-8", errors="replace")
                    if isinstance(raw, (bytes, bytearray))
                    else str(raw)
                )
            clean_text = _strip_json_xssi_prefix(text)
            kernels = json.loads(clean_text) if clean_text.strip() else []
            break
        except urllib.error.HTTPError as exc:
            code = int(getattr(exc, "code", 0) or 0)
            try:
                exc.close()
            except Exception:
                pass
            detail = _redact_proxy_token(str(exc), proxy_token)
            if code in (401, 403):
                return False, "AUTH_ERROR", f"HTTP {code}: {detail}"
            if code == 404:
                return False, "NOT_FOUND", f"HTTP 404: {detail}"
            retryable = code == 429 or code >= 500
            err_result = (False, "ERROR", f"HTTP {code or '?'}: {detail}")
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
            retryable = True
            err_result = (False, "ERROR", _redact_proxy_token(str(exc), proxy_token))

        if not retryable or attempt + 1 >= max_attempts:
            assert err_result is not None
            return err_result
        if retry_delay > 0:
            if stop_event is not None:
                if stop_event.wait(retry_delay):
                    return False, "ERROR", "代理探针已取消"
            else:
                sleep_fn(retry_delay)

    if not isinstance(kernels, list):
        return False, "ERROR", "运行时代理 /api/kernels 返回格式无效"

    all_items = [item for item in kernels if isinstance(item, Mapping)]
    matched = [
        item
        for item in all_items
        if kernel_id and str(item.get("id") or "").strip() == kernel_id
    ]
    inspect_list = matched if matched else all_items
    states = [
        str(item.get("execution_state") or "").strip().lower()
        for item in inspect_list
    ]
    all_states = [
        str(item.get("execution_state") or "").strip().lower()
        for item in all_items
    ]
    if any(st in ("busy", "starting") for st in states) or any(
        st in ("busy", "starting") for st in all_states
    ):
        kernel_state = "BUSY"
    elif any(st == "idle" for st in states):
        kernel_state = "IDLE"
    else:
        kernel_state = "ONLINE"

    if ping_sessions and not (stop_event is not None and stop_event.is_set()):
        sess_req = urllib.request.Request(
            f"{base}/api/sessions", headers=headers, method="GET"
        )
        try:
            with req_open(sess_req, timeout=min(eff_timeout, 8.0)) as s_resp:
                s_resp.read()
        except Exception:
            pass

    return True, kernel_state, f"runtime_proxy={kernel_state}"


def _probe_session_via_proxy(
    session_name: str,
    global_opts: grabber.GlobalCliOptions | None,
    *,
    timeout: float = 12.0,
    ping_sessions: bool = False,
    retries: int = 1,
    stop_event: threading.Event | None = None,
    proxy_probe_fn: Callable[..., tuple[bool, str, str]] | None = None,
) -> tuple[bool, str, str] | None:
    if proxy_probe_fn is not None:
        return proxy_probe_fn(
            session_name,
            ping_sessions=ping_sessions,
            timeout=timeout,
        )
    cli_cfg = global_opts.config if global_opts is not None else None
    info = _read_local_session_proxy_info(session_name, cli_cfg)
    if info is None:
        return None
    proxy_url, proxy_token, kernel_id = info
    return _probe_runtime_proxy_kernels(
        proxy_url,
        proxy_token,
        kernel_id=kernel_id,
        timeout=timeout,
        ping_sessions=ping_sessions,
        retries=retries,
        stop_event=stop_event,
    )


def _build_proxy_health_result(
    session_name: str,
    kernel_status: str,
    proxy_state: str,
    latency_ms: int,
    *,
    suffix: str = "",
) -> SessionHealthResult:
    eff_state = (
        proxy_state
        if proxy_state in ("BUSY", "IDLE") or kernel_status == "ONLINE"
        else kernel_status
    )
    if proxy_state == "BUSY":
        detail_msg = (
            f"状态 BUSY（笔记运行中），运行时代理心跳正常 ({latency_ms} ms)"
            "（已跳过内核注入以避免阻塞）"
        )
    else:
        detail_msg = f"状态 {eff_state}，运行时代理心跳正常 ({latency_ms} ms)"
    if suffix:
        detail_msg = f"{detail_msg}{suffix}"
    return SessionHealthResult(
        session_name=session_name,
        status_ok=True,
        ssh_ok=None,
        latency_ms=latency_ms,
        kernel_status=eff_state,
        detail=detail_msg,
        probe_channel="proxy",
    )

_SSH_FALLBACK_PATTERNS: tuple[str, ...] = (
    "no ssh public key",
    "missing pubkey",
    "unsupported key type",
    "ssh-rsa",
    "id_rsa",
    "failed to derive public key",
    "permission denied (publickey)",
    "403",
    "forbidden",
    "/colab/ssh",
    "websocket",
    "handshake",
    "proxycommand",
    "--proxy-mode",
    "kex_exchange_identification",
    "connection closed",
    "connection refused",
    "connection reset",
    "bad gateway",
    "502",
    "429",
)


def _should_use_ssh_wrapper(colab_bin: str) -> bool:
    if colab_bin == "colab":
        return True
    try:
        resolved = Path(colab_bin).resolve()
    except OSError:
        return False
    app_dir = Path(__file__).resolve().parent
    return resolved == (app_dir / "colab.cmd").resolve() or (
        (app_dir / ".venv") in resolved.parents
    )


def _is_ssh_fallback_error(returncode: int, combined_text: str) -> bool:
    """Return True if an SSH failure looks like key/403/255/ProxyCommand/tunnel error suitable for `colab exec` fallback."""
    lowered = combined_text.lower()
    if grabber.has_auth_error(lowered) and "403" not in lowered and "/colab/ssh" not in lowered:
        return False
    if "no active sessions" in lowered:
        return False
    if re.search(r"session\s+['\"]?[^'\"\n]+['\"]?\s+not\s+found", lowered):
        return False
    if returncode == 255:
        return True
    if any(pat in lowered for pat in _SSH_FALLBACK_PATTERNS):
        return True
    if returncode != 0 and "ssh" in lowered and any(
        tok in lowered for tok in ("not found", "not recognized", "command not found", "no such file")
    ):
        return True
    return False


@dataclass(frozen=True)
class SessionHealthResult:
    """Result of probing a Colab session's control-plane status and optional SSH tunnel."""

    session_name: str
    status_ok: bool
    ssh_ok: bool | None
    latency_ms: int
    kernel_status: str
    detail: str
    probe_channel: str = "ssh"


def probe_session_health(
    colab_bin: str,
    session_name: str,
    env: Mapping[str, str],
    global_opts: grabber.GlobalCliOptions | None = None,
    *,
    check_ssh: bool = True,
    prefer_proxy: bool = False,
    timeout: float = 20.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
    proxy_probe_fn: Callable[..., tuple[bool, str, str]] | None = None,
) -> SessionHealthResult:
    """Probe session status via `colab status` and verify connectivity via SSH or `colab exec` fallback."""
    target = session_name.strip() if isinstance(session_name, str) else ""
    if not target or target == "?":
        return SessionHealthResult(
            session_name=target,
            status_ok=False,
            ssh_ok=None,
            latency_ms=0,
            kernel_status="UNKNOWN",
            detail=ssh_helper.append_remediation(
                "会话名无效（孤儿会话 [?] 无法按会话名探测）",
                context="probe",
            ),
            probe_channel="status",
        )

    if stop_event is not None and stop_event.is_set():
        return SessionHealthResult(
            session_name=target,
            status_ok=False,
            ssh_ok=None,
            latency_ms=0,
            kernel_status="CANCELLED",
            detail="探针已取消",
            probe_channel="status",
        )

    start_ts = time.monotonic()
    if (
        check_ssh
        and prefer_proxy
        and proxy_probe_fn is None
        and runner is subprocess.run
        and _should_use_ssh_wrapper(colab_bin)
    ):
        cli_cfg = global_opts.config if global_opts is not None else None
        fast_info = _read_local_session_proxy_info_with_expiry(target, cli_cfg)
        if fast_info is not None:
            proxy_url, proxy_token, kernel_id, expires_at = fast_info
            if (
                expires_at is not None
                and (expires_at - datetime.now(timezone.utc)).total_seconds() >= 360.0
            ):
                proxy_ok, proxy_state, _proxy_detail = _probe_runtime_proxy_kernels(
                    proxy_url,
                    proxy_token,
                    kernel_id=kernel_id,
                    timeout=min(max(1.0, float(timeout)), 15.0),
                    ping_sessions=True,
                    retries=1,
                    stop_event=stop_event,
                )
                if proxy_ok:
                    latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
                    return _build_proxy_health_result(
                        target,
                        proxy_state,
                        proxy_state,
                        latency_ms,
                        suffix="（直连代理快路径）",
                    )
                if stop_event is not None and stop_event.is_set():
                    latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
                    return SessionHealthResult(
                        session_name=target,
                        status_ok=False,
                        ssh_ok=None,
                        latency_ms=latency_ms,
                        kernel_status="CANCELLED",
                        detail="探针已取消",
                        probe_channel="status",
                    )

    status_cmd = grabber.build_colab_cmd(colab_bin, ["status", "-s", target], global_opts)
    try:
        proc = _exec_ops_command(
            status_cmd,
            env=env,
            timeout=timeout,
            runner=runner,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired:
        latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
        return SessionHealthResult(
            session_name=target,
            status_ok=False,
            ssh_ok=None,
            latency_ms=latency_ms,
            kernel_status="TIMEOUT",
            detail=ssh_helper.append_remediation(
                f"查询会话状态超时 ({timeout:g}s)",
                context="probe",
            ),
            probe_channel="status",
        )
    except OSError as exc:
        latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
        return SessionHealthResult(
            session_name=target,
            status_ok=False,
            ssh_ok=None,
            latency_ms=latency_ms,
            kernel_status="ERROR",
            detail=ssh_helper.append_remediation(
                f"启动 colab status 失败: {exc}",
                str(exc),
                context="probe",
            ),
            probe_channel="status",
        )

    if stop_event is not None and stop_event.is_set():
        latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
        return SessionHealthResult(
            session_name=target,
            status_ok=False,
            ssh_ok=None,
            latency_ms=latency_ms,
            kernel_status="CANCELLED",
            detail="探针已取消",
            probe_channel="status",
        )

    returncode = proc.returncode
    stdout = grabber.strip_colab_update_banner(_tail_text(proc.stdout))
    stderr = grabber.strip_colab_update_banner(_tail_text(proc.stderr))
    proc = None
    combined = f"{stdout}\n{stderr}"
    summary = grabber._summarize_output(stdout, stderr)

    if returncode != 0:
        latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
        return SessionHealthResult(
            session_name=target,
            status_ok=False,
            ssh_ok=None,
            latency_ms=latency_ms,
            kernel_status="ERROR",
            detail=ssh_helper.append_remediation(
                f"colab status 退出码 {returncode}: {summary}",
                combined,
                context="probe",
            ),
            probe_channel="status",
        )

    lowered = combined.lower()
    if "not found" in lowered or "no active sessions" in lowered:
        latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
        return SessionHealthResult(
            session_name=target,
            status_ok=False,
            ssh_ok=None,
            latency_ms=latency_ms,
            kernel_status="NOT_FOUND",
            detail=ssh_helper.append_remediation(
                f"会话不存在或已释放: {summary}",
                combined,
                context="probe",
            ),
            probe_channel="status",
        )
    if grabber.has_auth_error(combined):
        latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
        return SessionHealthResult(
            session_name=target,
            status_ok=False,
            ssh_ok=None,
            latency_ms=latency_ms,
            kernel_status="AUTH_ERROR",
            detail=ssh_helper.append_remediation(
                f"Colab 认证失败或已过期: {summary}",
                combined,
                context="probe",
            ),
            probe_channel="status",
        )

    status_match = _KERNEL_STATUS_RE.search(stdout)
    if status_match:
        kernel_status = status_match.group(1).upper()
    elif re.search(r"\bBUSY\b", stdout, re.IGNORECASE):
        kernel_status = "BUSY"
    elif re.search(r"\bIDLE\b", stdout, re.IGNORECASE):
        kernel_status = "IDLE"
    else:
        kernel_status = "ONLINE"

    if not check_ssh:
        latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
        return SessionHealthResult(
            session_name=target,
            status_ok=True,
            ssh_ok=None,
            latency_ms=latency_ms,
            kernel_status=kernel_status,
            detail=f"状态 {kernel_status}（未启用 SSH 探针，耗时 {latency_ms} ms）",
            probe_channel="status",
        )

    can_use_proxy = (proxy_probe_fn is not None) or (
        runner is subprocess.run and _should_use_ssh_wrapper(colab_bin)
    )
    if can_use_proxy:
        proxy_res = _probe_session_via_proxy(
            target,
            global_opts,
            timeout=min(max(1.0, float(timeout)), 15.0),
            ping_sessions=prefer_proxy,
            retries=1,
            stop_event=stop_event,
            proxy_probe_fn=proxy_probe_fn,
        )
        if proxy_res is not None:
            proxy_ok, proxy_state, _proxy_detail = proxy_res
            if proxy_ok:
                if proxy_state in ("BUSY", "IDLE") or kernel_status == "ONLINE":
                    kernel_status = proxy_state
                if prefer_proxy or proxy_state == "BUSY":
                    latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
                    return _build_proxy_health_result(
                        target,
                        kernel_status,
                        proxy_state,
                        latency_ms,
                    )

    if stop_event is not None and stop_event.is_set():
        latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
        return SessionHealthResult(
            session_name=target,
            status_ok=True,
            ssh_ok=False,
            latency_ms=latency_ms,
            kernel_status=kernel_status,
            detail=f"状态 {kernel_status}，探针已取消",
            probe_channel="status",
        )

    prereq = ssh_helper.check_ssh_prerequisites() if runner is subprocess.run else None
    try_ssh = True if prereq is None else prereq.ready
    fallback_reason = ""

    if try_ssh:
        ssh_sub_args = ["ssh", "-s", target, "--", "echo", "COLAB_AUTO_PROBE_OK"]
        if runner is subprocess.run and _should_use_ssh_wrapper(colab_bin):
            ssh_cmd = ssh_helper.build_ssh_wrapper_cmd(colab_bin, ssh_sub_args, global_opts)
        else:
            ssh_cmd = grabber.build_colab_cmd(colab_bin, ssh_sub_args, global_opts)

        ssh_proc = None
        ssh_timeout_exc: subprocess.TimeoutExpired | None = None
        ssh_os_exc: OSError | None = None
        if not _acquire_ssh_lock(stop_event):
            if stop_event is not None and stop_event.is_set():
                latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
                return SessionHealthResult(
                    session_name=target,
                    status_ok=True,
                    ssh_ok=False,
                    latency_ms=latency_ms,
                    kernel_status=kernel_status,
                    detail=f"状态 {kernel_status}，SSH 探针已取消",
                    probe_channel="ssh",
                )
            fallback_reason = "SSH 通道并发忙已自动跳过"
        else:
            try:
                ssh_proc = _exec_ops_command(
                    ssh_cmd,
                    env=env,
                    timeout=timeout,
                    runner=runner,
                    stop_event=stop_event,
                )
            except subprocess.TimeoutExpired as exc:
                ssh_timeout_exc = exc
            except OSError as exc:
                ssh_os_exc = exc
            finally:
                _SSH_OPS_LOCK.release()

        if ssh_timeout_exc is not None:
            if prefer_proxy and can_use_proxy and not (stop_event is not None and stop_event.is_set()):
                re_res = _probe_session_via_proxy(
                    target,
                    global_opts,
                    timeout=min(max(1.0, float(timeout)), 10.0),
                    ping_sessions=True,
                    retries=0,
                    stop_event=stop_event,
                    proxy_probe_fn=proxy_probe_fn,
                )
                if re_res is not None and re_res[0]:
                    latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
                    return _build_proxy_health_result(
                        target,
                        kernel_status,
                        re_res[1],
                        latency_ms,
                        suffix="（SSH 超时后代理复核正常）",
                    )
            latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
            return SessionHealthResult(
                session_name=target,
                status_ok=True,
                ssh_ok=False,
                latency_ms=latency_ms,
                kernel_status=kernel_status,
                detail=ssh_helper.append_remediation(
                    f"状态 {kernel_status}，SSH 探针超时 ({timeout:g}s)",
                    context="probe",
                ),
                probe_channel="ssh",
            )
        if ssh_os_exc is not None:
            latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
            return SessionHealthResult(
                session_name=target,
                status_ok=True,
                ssh_ok=False,
                latency_ms=latency_ms,
                kernel_status=kernel_status,
                detail=ssh_helper.append_remediation(
                    f"状态 {kernel_status}，启动 SSH 探针失败: {ssh_os_exc}",
                    str(ssh_os_exc),
                    context="probe",
                ),
                probe_channel="ssh",
            )

        if stop_event is not None and stop_event.is_set():
            latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
            return SessionHealthResult(
                session_name=target,
                status_ok=True,
                ssh_ok=False,
                latency_ms=latency_ms,
                kernel_status=kernel_status,
                detail=f"状态 {kernel_status}，SSH 探针已取消",
                probe_channel="ssh",
            )

        if ssh_proc is not None:
            raw_ssh_stdout = ssh_proc.stdout or ""
            ssh_rc = ssh_proc.returncode
            ssh_ok = ssh_rc == 0 and "COLAB_AUTO_PROBE_OK" in raw_ssh_stdout
            ssh_stdout = grabber.strip_colab_update_banner(_tail_text(raw_ssh_stdout))
            ssh_stderr = grabber.strip_colab_update_banner(_tail_text(ssh_proc.stderr))
            raw_ssh_stdout = ""
            ssh_proc = None
            ssh_combined = f"{ssh_stdout}\n{ssh_stderr}"
            if ssh_ok:
                latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
                return SessionHealthResult(
                    session_name=target,
                    status_ok=True,
                    ssh_ok=True,
                    latency_ms=latency_ms,
                    kernel_status=kernel_status,
                    detail=f"状态 {kernel_status}，SSH 连通正常 ({latency_ms} ms)",
                    probe_channel="ssh",
                )

            if not _is_ssh_fallback_error(ssh_rc, ssh_combined):
                latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
                ssh_summary = grabber._summarize_output(ssh_stdout, ssh_stderr)
                return SessionHealthResult(
                    session_name=target,
                    status_ok=True,
                    ssh_ok=False,
                    latency_ms=latency_ms,
                    kernel_status=kernel_status,
                    detail=ssh_helper.append_remediation(
                        f"状态 {kernel_status}，SSH 探针异常 (退出码 {ssh_rc}): {ssh_summary}",
                        ssh_combined,
                        context="probe",
                    ),
                    probe_channel="ssh",
                )
            fallback_reason = f"SSH 不可用(退出码 {ssh_rc})已自动回退"
    elif prereq is not None:
        fallback_reason = f"{prereq.summary}，已自动回退"

    if stop_event is not None and stop_event.is_set():
        latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
        return SessionHealthResult(
            session_name=target,
            status_ok=True,
            ssh_ok=False,
            latency_ms=latency_ms,
            kernel_status=kernel_status,
            detail=f"状态 {kernel_status}，内核探针已取消",
            probe_channel="exec",
        )

    # Fallback: probe remote Jupyter kernel via `colab exec` stdin channel
    if prefer_proxy and kernel_status == "BUSY":
        latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
        note = f"（{fallback_reason}）" if fallback_reason else ""
        return SessionHealthResult(
            session_name=target,
            status_ok=True,
            ssh_ok=None,
            latency_ms=latency_ms,
            kernel_status=kernel_status,
            detail=f"状态 BUSY（笔记正在运行，控制面在线，已跳过内核注入以免阻塞）{note}",
            probe_channel="status",
        )

    if prefer_proxy and can_use_proxy:
        re_res = _probe_session_via_proxy(
            target,
            global_opts,
            timeout=min(max(1.0, float(timeout)), 10.0),
            ping_sessions=True,
            retries=0,
            stop_event=stop_event,
            proxy_probe_fn=proxy_probe_fn,
        )
        if re_res is not None and re_res[0]:
            latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
            note = f"（{fallback_reason}）" if fallback_reason else ""
            return _build_proxy_health_result(
                target,
                kernel_status,
                re_res[1],
                latency_ms,
                suffix=note,
            )

    exec_cmd = grabber.build_colab_cmd(
        colab_bin,
        ["exec", "-s", target, "--timeout", f"{max(1.0, float(timeout)):g}"],
        global_opts,
    )
    try:
        exec_proc = _exec_ops_command(
            exec_cmd,
            env=env,
            timeout=timeout,
            runner=runner,
            input_text=_EXEC_PROBE_CODE,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired:
        if can_use_proxy and not (stop_event is not None and stop_event.is_set()):
            re_res = _probe_session_via_proxy(
                target,
                global_opts,
                timeout=min(max(1.0, float(timeout)), 10.0),
                ping_sessions=prefer_proxy,
                retries=0,
                stop_event=stop_event,
                proxy_probe_fn=proxy_probe_fn,
            )
            if re_res is not None and re_res[0] and (re_res[1] == "BUSY" or prefer_proxy):
                latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
                suffix = (
                    "（笔记运行中，内核探针让位于笔记执行）"
                    if re_res[1] == "BUSY"
                    else "（内核探针超时后代理复核正常）"
                )
                return _build_proxy_health_result(
                    target,
                    kernel_status,
                    re_res[1],
                    latency_ms,
                    suffix=suffix,
                )
        latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
        return SessionHealthResult(
            session_name=target,
            status_ok=True,
            ssh_ok=False,
            latency_ms=latency_ms,
            kernel_status=kernel_status,
            detail=ssh_helper.append_remediation(
                f"状态 {kernel_status}，内核探针 (colab exec) 超时 ({timeout:g}s)",
                context="probe",
            ),
            probe_channel="exec",
        )
    except OSError as exc:
        latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
        return SessionHealthResult(
            session_name=target,
            status_ok=True,
            ssh_ok=False,
            latency_ms=latency_ms,
            kernel_status=kernel_status,
            detail=ssh_helper.append_remediation(
                f"状态 {kernel_status}，启动内核探针 (colab exec) 失败: {exc}",
                str(exc),
                context="probe",
            ),
            probe_channel="exec",
        )

    if stop_event is not None and stop_event.is_set():
        latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
        return SessionHealthResult(
            session_name=target,
            status_ok=True,
            ssh_ok=False,
            latency_ms=latency_ms,
            kernel_status=kernel_status,
            detail=f"状态 {kernel_status}，内核探针已取消",
            probe_channel="exec",
        )

    latency_ms = max(0, int(round((time.monotonic() - start_ts) * 1000)))
    raw_exec_stdout = exec_proc.stdout or ""
    exec_rc = exec_proc.returncode
    exec_ok = exec_rc == 0 and "COLAB_AUTO_PROBE_OK" in raw_exec_stdout
    exec_stdout = grabber.strip_colab_update_banner(_tail_text(raw_exec_stdout))
    exec_stderr = grabber.strip_colab_update_banner(_tail_text(exec_proc.stderr))
    raw_exec_stdout = ""
    exec_proc = None
    exec_combined = f"{exec_stdout}\n{exec_stderr}"
    if exec_ok:
        note = f"（{fallback_reason}）" if fallback_reason else ""
        return SessionHealthResult(
            session_name=target,
            status_ok=True,
            ssh_ok=None,
            latency_ms=latency_ms,
            kernel_status=kernel_status,
            detail=f"状态 {kernel_status}，内核探针 (colab exec) 连通正常 ({latency_ms} ms){note}",
            probe_channel="exec",
        )

    exec_summary = grabber._summarize_output(exec_stdout, exec_stderr)
    exec_lower = exec_combined.lower()
    if grabber.has_auth_error(exec_combined):
        return SessionHealthResult(
            session_name=target,
            status_ok=False,
            ssh_ok=None,
            latency_ms=latency_ms,
            kernel_status="AUTH_ERROR",
            detail=ssh_helper.append_remediation(
                f"Colab 认证失败或已过期 (colab exec): {exec_summary}",
                exec_combined,
                context="probe",
            ),
            probe_channel="exec",
        )
    if "appears to be lost" in exec_lower or "not found" in exec_lower:
        return SessionHealthResult(
            session_name=target,
            status_ok=False,
            ssh_ok=None,
            latency_ms=latency_ms,
            kernel_status="NOT_FOUND",
            detail=ssh_helper.append_remediation(
                f"会话已丢失或不存在 (colab exec): {exec_summary}",
                exec_combined,
                context="probe",
            ),
            probe_channel="exec",
        )

    return SessionHealthResult(
        session_name=target,
        status_ok=True,
        ssh_ok=False,
        latency_ms=latency_ms,
        kernel_status=kernel_status,
        detail=ssh_helper.append_remediation(
            f"状态 {kernel_status}，内核探针 (colab exec) 异常 (退出码 {exec_rc}): {exec_summary}",
            exec_combined,
            context="probe",
        ),
        probe_channel="exec",
    )


def restart_session_kernel(
    colab_bin: str,
    session_name: str,
    env: Mapping[str, str],
    global_opts: grabber.GlobalCliOptions | None = None,
    *,
    timeout: float = 30.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> tuple[bool, str]:
    """Restart the remote Jupyter kernel for `session_name` via `colab restart-kernel`."""
    target = session_name.strip() if isinstance(session_name, str) else ""
    if not target or target == "?":
        return False, ssh_helper.append_remediation(
            "会话名无效，无法重启内核",
            context="restart_kernel",
        )
    if stop_event is not None and stop_event.is_set():
        return False, "重启内核已取消"
    cmd = grabber.build_colab_cmd(colab_bin, ["restart-kernel", "-s", target], global_opts)
    try:
        proc = _exec_ops_command(
            cmd,
            env=env,
            timeout=timeout,
            runner=runner,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired:
        return False, ssh_helper.append_remediation(
            f"重启内核超时 ({timeout:g}s)",
            context="restart_kernel",
        )
    except OSError as exc:
        return False, ssh_helper.append_remediation(
            f"启动 colab restart-kernel 失败: {exc}",
            str(exc),
            context="restart_kernel",
        )

    returncode = proc.returncode
    stdout = grabber.strip_colab_update_banner(_tail_text(proc.stdout))
    stderr = grabber.strip_colab_update_banner(_tail_text(proc.stderr))
    proc = None
    summary = grabber._summarize_output(stdout, stderr)
    if returncode == 0:
        return True, f"已重启会话 {target} 内核 ({summary})"
    return False, ssh_helper.append_remediation(
        f"重启内核失败 (退出码 {returncode}): {summary}",
        f"{stdout}\n{stderr}",
        context="restart_kernel",
    )


def interrupt_session_kernel(
    session_name: str,
    global_opts: grabber.GlobalCliOptions | None = None,
    *,
    timeout: float = 10.0,
    urlopen_fn: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """Send SIGINT to the remote Jupyter kernel via runtime proxy `/api/kernels/{id}/interrupt`."""
    target = session_name.strip() if isinstance(session_name, str) else ""
    if not target or target == "?":
        return False, "会话名无效，无法发送远端中断信号"

    cli_cfg = getattr(global_opts, "config", None) if global_opts is not None else None
    info = _read_local_session_proxy_info(target, cli_cfg)
    if info is None:
        return False, "未找到本地会话代理信息，无法发送远端中断信号"

    proxy_url, proxy_token, cached_kid = info
    base = proxy_url.strip().rstrip("/")
    if not base or not proxy_token:
        return False, "未找到本地会话代理信息，无法发送远端中断信号"

    eff_timeout = max(1.0, float(timeout))
    req_open = urllib.request.urlopen if urlopen_fn is None else urlopen_fn
    headers = {
        "X-Colab-Runtime-Proxy-Token": proxy_token,
        "X-Colab-Client-Agent": "colab-cli",
        "Accept": "application/json",
    }

    def _close_http_error(exc: urllib.error.HTTPError) -> None:
        close_fn = getattr(exc, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    def _discover_kernel_id() -> tuple[str | None, str | None]:
        list_req = urllib.request.Request(
            f"{base}/api/kernels",
            headers=headers,
            method="GET",
        )
        try:
            with req_open(list_req, timeout=eff_timeout) as resp:
                raw = resp.read()
                text = (
                    raw.decode("utf-8", errors="replace")
                    if isinstance(raw, (bytes, bytearray))
                    else str(raw)
                )
        except urllib.error.HTTPError as exc:
            code = int(getattr(exc, "code", 0) or 0)
            _close_http_error(exc)
            if code in (401, 403):
                return None, "远端代理认证失效 (HTTP 401/403)"
            if code == 404:
                return None, "远端内核或运行时不存在 (HTTP 404)"
            detail = _redact_proxy_token(str(exc), proxy_token)
            return None, f"查询远端内核列表失败 (HTTP {code or '?'}): {detail}"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            return None, f"查询远端内核列表异常: {_redact_proxy_token(str(exc), proxy_token)}"

        clean_text = _strip_json_xssi_prefix(text)
        try:
            kernels = json.loads(clean_text) if clean_text.strip() else []
        except (ValueError, json.JSONDecodeError) as exc:
            return None, f"解析远端内核列表失败: {_redact_proxy_token(str(exc), proxy_token)}"

        if not isinstance(kernels, list):
            return None, "远端未发现运行中的内核实例"

        first_id: str | None = None
        for item in kernels:
            if not isinstance(item, Mapping):
                continue
            item_id = str(item.get("id") or "").strip()
            if not item_id:
                continue
            if first_id is None:
                first_id = item_id
            state = str(item.get("execution_state") or "").strip().lower()
            if state in ("busy", "starting"):
                return item_id, None

        if first_id is not None:
            return first_id, None
        return None, "远端未发现运行中的内核实例"

    kid = cached_kid.strip() if isinstance(cached_kid, str) and cached_kid.strip() else None
    used_cached_id = kid is not None
    if not kid:
        kid, disc_err = _discover_kernel_id()
        if not kid:
            return False, disc_err or "远端未发现运行中的内核实例"

    for _attempt in range(2):
        int_req = urllib.request.Request(
            f"{base}/api/kernels/{quote(kid, safe='')}/interrupt",
            data=b"",
            headers=headers,
            method="POST",
        )
        try:
            with req_open(int_req, timeout=eff_timeout) as resp:
                status = getattr(resp, "status", None)
                if status is None and hasattr(resp, "getcode"):
                    status = resp.getcode()
                if status is None or (200 <= int(status) < 300):
                    return True, f"已向会话 {target} 远端内核发送中断信号 (SIGINT)"
                status_int = int(status)
                if status_int in (401, 403):
                    return False, "远端代理认证失效 (HTTP 401/403)"
                if status_int == 404:
                    if used_cached_id:
                        used_cached_id = False
                        kid, disc_err = _discover_kernel_id()
                        if not kid:
                            if disc_err == "远端未发现运行中的内核实例":
                                return False, "远端内核或运行时不存在 (HTTP 404)"
                            return False, disc_err or "远端内核或运行时不存在 (HTTP 404)"
                        continue
                    return False, "远端内核或运行时不存在 (HTTP 404)"
                return False, f"发送远端中断信号失败 (HTTP {status_int})"
        except urllib.error.HTTPError as exc:
            code = int(getattr(exc, "code", 0) or 0)
            _close_http_error(exc)
            if code in (401, 403):
                return False, "远端代理认证失效 (HTTP 401/403)"
            if code == 404:
                if used_cached_id:
                    used_cached_id = False
                    kid, disc_err = _discover_kernel_id()
                    if not kid:
                        if disc_err == "远端未发现运行中的内核实例":
                            return False, "远端内核或运行时不存在 (HTTP 404)"
                        return False, disc_err or "远端内核或运行时不存在 (HTTP 404)"
                    continue
                return False, "远端内核或运行时不存在 (HTTP 404)"
            detail = _redact_proxy_token(str(exc), proxy_token)
            return False, f"发送远端中断信号失败 (HTTP {code or '?'}): {detail}"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            detail = _redact_proxy_token(str(exc), proxy_token)
            return False, f"发送远端中断信号失败: {detail}"

    return False, "远端内核或运行时不存在 (HTTP 404)"


def create_cpu_session(
    colab_bin: str,
    env: Mapping[str, str],
    global_opts: grabber.GlobalCliOptions | None = None,
    *,
    session_name: str | None = None,
    high_mem: bool = False,
    timeout: float = 90.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> tuple[bool, str | None, str]:
    """Allocate a CPU runtime via `colab new` without GPU/TPU flags."""
    if stop_event is not None and stop_event.is_set():
        return False, None, "创建 CPU 会话已取消"
    sub_args = ["new"]
    clean_name = session_name.strip() if isinstance(session_name, str) and session_name.strip() else None
    if clean_name:
        sub_args.extend(["-s", clean_name])
    if high_mem:
        sub_args.append("--high-mem")

    cmd = grabber.build_colab_cmd(colab_bin, sub_args, global_opts)
    try:
        proc = _exec_ops_command(
            cmd,
            env=env,
            timeout=timeout,
            runner=runner,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired as exc:
        partial_out = exc.stdout if isinstance(exc.stdout, str) else ""
        match = grabber.CREATING_SESSION_RE.search(partial_out)
        parsed = match.group(1) if match else clean_name
        partial_tail = _tail_text(partial_out)
        partial_out = ""
        return False, parsed, ssh_helper.append_remediation(
            f"创建 CPU 会话超时 ({timeout:g}s)",
            partial_tail,
            context="create_cpu",
        )
    except OSError as exc:
        return False, None, ssh_helper.append_remediation(
            f"启动 colab new 失败: {exc}",
            str(exc),
            context="create_cpu",
        )

    raw_stdout = proc.stdout or ""
    match = grabber.CREATING_SESSION_RE.search(raw_stdout)
    parsed_name = match.group(1) if match else clean_name
    returncode = proc.returncode
    stdout = grabber.strip_colab_update_banner(_tail_text(raw_stdout))
    stderr = grabber.strip_colab_update_banner(_tail_text(proc.stderr))
    raw_stdout = ""
    proc = None
    summary = grabber._summarize_output(stdout, stderr)
    if returncode == 0:
        return True, parsed_name, summary
    return False, parsed_name, ssh_helper.append_remediation(
        f"创建 CPU 会话失败 (退出码 {returncode}): {summary}",
        f"{stdout}\n{stderr}",
        context="create_cpu",
    )


@dataclass(frozen=True)
class TelemetrySample:
    """Parsed `nvidia-smi` single-GPU telemetry snapshot."""

    timestamp_bjt: str
    gpu_name: str
    power_watts: float | None
    gpu_util_pct: float | None
    mem_used_mb: float | None
    mem_total_mb: float | None
    temp_c: float | None
    raw_output: str


def _parse_nvidia_metric(token: str) -> tuple[bool, float | None]:
    clean = token.strip()
    if clean.upper() in _NVIDIA_NA_TOKENS:
        return True, None
    cleaned_num = _NVIDIA_UNIT_SUFFIX_RE.sub("", clean).strip()
    if not cleaned_num:
        return False, None
    try:
        value = float(cleaned_num)
    except ValueError:
        return False, None
    if not math.isfinite(value):
        return False, None
    return True, value


def parse_nvidia_smi_output(
    text: str,
    *,
    clock: Callable[[], datetime] = grabber.now_bjt,
) -> TelemetrySample | None:
    """Parse `nvidia-smi --query-gpu=... --format=csv,noheader,nounits` output."""
    if not isinstance(text, str) or not text.strip():
        return None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or "," not in line:
            continue
        lowered = line.lower()
        if "nvidia-smi has failed" in lowered or "no devices were found" in lowered:
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 6:
            continue

        gpu_name = ", ".join(parts[:-5]).strip()
        if not gpu_name or gpu_name.lower() == "name":
            continue

        parsed_metrics: list[float | None] = []
        valid_row = True
        for metric_tok in parts[-5:]:
            recognized, val = _parse_nvidia_metric(metric_tok)
            if not recognized:
                valid_row = False
                break
            parsed_metrics.append(val)
        if not valid_row:
            continue

        power_watts, gpu_util_pct, mem_used_mb, mem_total_mb, temp_c = parsed_metrics
        return TelemetrySample(
            timestamp_bjt=grabber._format_bjt(clock()),
            gpu_name=gpu_name,
            power_watts=power_watts,
            gpu_util_pct=gpu_util_pct,
            mem_used_mb=mem_used_mb,
            mem_total_mb=mem_total_mb,
            temp_c=temp_c,
            raw_output=_tail_text(text.strip(), 4096),
        )
    return None


def _format_telemetry_summary(sample: TelemetrySample) -> str:
    power_str = f"{sample.power_watts:.1f}W" if sample.power_watts is not None else "N/A"
    util_str = f"{sample.gpu_util_pct:.0f}%" if sample.gpu_util_pct is not None else "N/A"
    mem_str = (
        f"{sample.mem_used_mb:.0f}/{sample.mem_total_mb:.0f}MB"
        if sample.mem_used_mb is not None and sample.mem_total_mb is not None
        else "N/A"
    )
    temp_str = f"{sample.temp_c:.0f}C" if sample.temp_c is not None else "N/A"
    return f"{sample.gpu_name} | 功耗 {power_str} | 利用率 {util_str} | 显存 {mem_str} | 温度 {temp_str}"


def query_gpu_telemetry(
    colab_bin: str,
    session_name: str,
    env: Mapping[str, str],
    global_opts: grabber.GlobalCliOptions | None = None,
    *,
    timeout: float = 20.0,
    clock: Callable[[], datetime] = grabber.now_bjt,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
    proxy_probe_fn: Callable[..., tuple[bool, str, str]] | None = None,
) -> tuple[bool, TelemetrySample | None, str]:
    """Query live GPU metrics from `session_name` via `colab ssh` with automatic `colab exec` fallback."""
    target = session_name.strip() if isinstance(session_name, str) else ""
    if not target or target == "?":
        return False, None, ssh_helper.append_remediation(
            "会话名无效，无法采集 GPU 遥测",
            context="telemetry",
        )

    if stop_event is not None and stop_event.is_set():
        return False, None, "GPU 遥测已取消"

    can_use_proxy = (proxy_probe_fn is not None) or (
        runner is subprocess.run and _should_use_ssh_wrapper(colab_bin)
    )
    prereq = ssh_helper.check_ssh_prerequisites() if runner is subprocess.run else None
    try_ssh = True if prereq is None else prereq.ready

    ssh_in_cooldown = try_ssh and _is_ssh_telemetry_in_cooldown(target)
    pre_proxy_res: tuple[bool, str, str] | None = None
    if ssh_in_cooldown and can_use_proxy:
        pre_proxy_res = _probe_session_via_proxy(
            target,
            global_opts,
            timeout=min(max(1.0, float(timeout)), 12.0),
            ping_sessions=False,
            retries=1,
            stop_event=stop_event,
            proxy_probe_fn=proxy_probe_fn,
        )
        if pre_proxy_res is not None and pre_proxy_res[0] and pre_proxy_res[1] == "BUSY":
            return (
                False,
                None,
                f"{KERNEL_BUSY_MARKER}: 内核正在运行笔记代码 (BUSY)，SSH 处于失败冷却期，已跳过 SSH 与 colab exec 遥测以免阻塞或干扰笔记",
            )

    if try_ssh and not ssh_in_cooldown:
        ssh_sub_args = [
            "ssh",
            "-s",
            target,
            "--",
            "nvidia-smi",
            "--query-gpu=name,power.draw,utilization.gpu,memory.used,memory.total,temperature.gpu",
            "--format=csv,noheader,nounits",
        ]
        if runner is subprocess.run and _should_use_ssh_wrapper(colab_bin):
            cmd = ssh_helper.build_ssh_wrapper_cmd(colab_bin, ssh_sub_args, global_opts)
        else:
            cmd = grabber.build_colab_cmd(colab_bin, ssh_sub_args, global_opts)

        proc = None
        ssh_timeout_exc: subprocess.TimeoutExpired | None = None
        ssh_os_exc: OSError | None = None
        if not _acquire_ssh_lock(stop_event):
            if stop_event is not None and stop_event.is_set():
                return False, None, "GPU 遥测已取消"
        else:
            try:
                proc = _exec_ops_command(
                    cmd,
                    env=env,
                    timeout=timeout,
                    runner=runner,
                    stop_event=stop_event,
                )
            except subprocess.TimeoutExpired as exc:
                ssh_timeout_exc = exc
            except OSError as exc:
                ssh_os_exc = exc
            finally:
                _SSH_OPS_LOCK.release()

        if ssh_timeout_exc is not None:
            _record_ssh_telemetry_failure(target)
            if not can_use_proxy:
                return False, None, ssh_helper.append_remediation(
                    f"GPU 遥测查询超时 ({timeout:g}s)",
                    context="telemetry",
                )
            proc = None
        elif ssh_os_exc is not None:
            return False, None, ssh_helper.append_remediation(
                f"启动 GPU 遥测查询失败: {ssh_os_exc}",
                str(ssh_os_exc),
                context="telemetry",
            )

        if stop_event is not None and stop_event.is_set():
            return False, None, "GPU 遥测已取消"

        if proc is not None:
            returncode = proc.returncode
            stdout = _tail_text(proc.stdout)
            stderr = _tail_text(proc.stderr)
            proc = None
            combined = f"{stdout}\n{stderr}"
            summary = grabber._summarize_output(stdout, stderr)
            if returncode == 0:
                sample = parse_nvidia_smi_output(stdout, clock=clock)
                if sample is not None:
                    _record_ssh_telemetry_success(target)
                    return True, sample, _format_telemetry_summary(sample)
                if not _is_ssh_fallback_error(0, combined):
                    return False, None, ssh_helper.append_remediation(
                        f"未能解析 nvidia-smi 输出: {summary}",
                        combined,
                        context="telemetry",
                    )
                _record_ssh_telemetry_failure(target)
            elif not _is_ssh_fallback_error(returncode, combined):
                return False, None, ssh_helper.append_remediation(
                    f"GPU 遥测退出码 {returncode}: {summary}",
                    combined,
                    context="telemetry",
                )
            else:
                _record_ssh_telemetry_failure(target)

    if stop_event is not None and stop_event.is_set():
        return False, None, "GPU 遥测已取消"

    if can_use_proxy:
        proxy_res = (
            pre_proxy_res
            if pre_proxy_res is not None
            else _probe_session_via_proxy(
                target,
                global_opts,
                timeout=min(max(1.0, float(timeout)), 12.0),
                ping_sessions=False,
                retries=1,
                stop_event=stop_event,
                proxy_probe_fn=proxy_probe_fn,
            )
        )
        if proxy_res is not None and proxy_res[0] and proxy_res[1] == "BUSY":
            return (
                False,
                None,
                f"{KERNEL_BUSY_MARKER}: 内核正在运行笔记代码 (BUSY)，已跳过 colab exec 遥测以免阻塞或干扰笔记（SSH 通道暂不可用）",
            )

    exec_cmd = grabber.build_colab_cmd(
        colab_bin,
        ["exec", "-s", target, "--timeout", f"{max(1.0, float(timeout)):g}"],
        global_opts,
    )
    try:
        exec_proc = _exec_ops_command(
            exec_cmd,
            env=env,
            timeout=timeout,
            runner=runner,
            input_text=_EXEC_NVIDIA_SMI_CODE,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired:
        if can_use_proxy and not (stop_event is not None and stop_event.is_set()):
            re_res = _probe_session_via_proxy(
                target,
                global_opts,
                timeout=min(max(1.0, float(timeout)), 10.0),
                ping_sessions=False,
                retries=0,
                stop_event=stop_event,
                proxy_probe_fn=proxy_probe_fn,
            )
            if re_res is not None and re_res[0] and re_res[1] == "BUSY":
                return (
                    False,
                    None,
                    f"{KERNEL_BUSY_MARKER}: 内核正在运行笔记代码 (BUSY)，colab exec 遥测超时后复核确认内核忙碌（视为活跃，已跳过以免干扰）",
                )
        return False, None, ssh_helper.append_remediation(
            f"GPU 遥测 (colab exec) 查询超时 ({timeout:g}s)",
            context="telemetry",
        )
    except OSError as exc:
        return False, None, ssh_helper.append_remediation(
            f"启动 GPU 遥测 (colab exec) 失败: {exc}",
            str(exc),
            context="telemetry",
        )

    if stop_event is not None and stop_event.is_set():
        return False, None, "GPU 遥测已取消"

    exec_rc = exec_proc.returncode
    exec_stdout = _tail_text(exec_proc.stdout)
    exec_stderr = _tail_text(exec_proc.stderr)
    exec_proc = None
    exec_combined = f"{exec_stdout}\n{exec_stderr}"
    exec_summary = grabber._summarize_output(exec_stdout, exec_stderr)
    if exec_rc != 0:
        return False, None, ssh_helper.append_remediation(
            f"GPU 遥测 (colab exec) 退出码 {exec_rc}: {exec_summary}",
            exec_combined,
            context="telemetry",
        )

    sample = parse_nvidia_smi_output(exec_stdout, clock=clock)
    if sample is None:
        return False, None, ssh_helper.append_remediation(
            f"未能解析 nvidia-smi 输出 (colab exec): {exec_summary}",
            exec_combined,
            context="telemetry",
        )

    return True, sample, _format_telemetry_summary(sample)


def _run_hook_command(
    colab_bin: str,
    subcommand_args: list[str],
    env: Mapping[str, str],
    global_opts: grabber.GlobalCliOptions | None,
    *,
    timeout: float | None,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    step_label: str,
    stop_event: threading.Event | None = None,
) -> tuple[bool, str]:
    if stop_event is not None and stop_event.is_set():
        return False, f"{step_label}已取消"
    cmd = grabber.build_colab_cmd(colab_bin, subcommand_args, global_opts)
    try:
        proc = _exec_ops_command(
            cmd,
            env=env,
            timeout=timeout,
            runner=runner,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired:
        timeout_desc = f" ({timeout:g}s)" if timeout is not None else ""
        return False, ssh_helper.append_remediation(
            f"{step_label}超时{timeout_desc}",
            context="post_grab",
        )
    except OSError as exc:
        return False, ssh_helper.append_remediation(
            f"启动{step_label}失败: {exc}",
            str(exc),
            context="post_grab",
        )

    if stop_event is not None and stop_event.is_set():
        return False, f"{step_label}已取消"

    returncode = proc.returncode
    stdout = _tail_text(proc.stdout)
    stderr = _tail_text(proc.stderr)
    proc = None
    summary = grabber._summarize_output(stdout, stderr)
    if returncode == 0:
        return True, summary
    return False, ssh_helper.append_remediation(
        f"{step_label}失败 (退出码 {returncode}): {summary}",
        f"{stdout}\n{stderr}",
        context="post_grab",
    )


def run_post_grab_hooks(
    colab_bin: str,
    session_name: str,
    env: Mapping[str, str],
    global_opts: grabber.GlobalCliOptions | None = None,
    *,
    mount_drive: bool = False,
    drive_mount_path: str = "/content/drive",
    install_packages: str = "",
    exec_script: str = "",
    exec_timeout: float = 300.0,
    clock: Callable[[], datetime] = grabber.now_bjt,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    log_callback: Callable[[str, str], None] | None = None,
    stop_event: threading.Event | None = None,
) -> list[tuple[str, bool, str]]:
    """Run post-allocation automation hooks: drivemount, install packages, and exec script."""
    results: list[tuple[str, bool, str]] = []
    target = session_name.strip() if isinstance(session_name, str) else ""
    if not target or target == "?":
        msg = ssh_helper.append_remediation(
            "会话名无效，跳过抢卡后自动化流水线",
            context="post_grab",
        )
        grabber.log(msg, clock=clock, level="WARN", log_callback=log_callback)
        return results

    if mount_drive and not (stop_event is not None and stop_event.is_set()):
        mount_path = (drive_mount_path or "").strip() or "/content/drive"
        grabber.log(
            f"[Post-Grab] 正在挂载 Google Drive 到 {mount_path} ({target})...",
            clock=clock,
            log_callback=log_callback,
        )
        ok, detail = _run_hook_command(
            colab_bin,
            ["drivemount", "-s", target, mount_path],
            env,
            global_opts,
            timeout=max(120.0, float(exec_timeout)),
            runner=runner,
            step_label="挂载 Google Drive",
            stop_event=stop_event,
        )
        grabber.log(
            f"[Post-Grab] drivemount {'成功' if ok else '失败'}: {detail}",
            clock=clock,
            level="INFO" if ok else "WARN",
            log_callback=log_callback,
        )
        results.append(("drivemount", ok, detail))

    packages = [
        pkg for pkg in re.split(r"[\s,]+", install_packages.strip()) if pkg
    ] if isinstance(install_packages, str) and install_packages.strip() else []
    if packages and not (stop_event is not None and stop_event.is_set()):
        grabber.log(
            f"[Post-Grab] 正在安装依赖包 ({', '.join(packages)})...",
            clock=clock,
            log_callback=log_callback,
        )
        ok, detail = _run_hook_command(
            colab_bin,
            ["install", "-s", target, *packages],
            env,
            global_opts,
            timeout=max(300.0, float(exec_timeout)),
            runner=runner,
            step_label="安装依赖包",
            stop_event=stop_event,
        )
        grabber.log(
            f"[Post-Grab] install {'成功' if ok else '失败'}: {detail}",
            clock=clock,
            level="INFO" if ok else "WARN",
            log_callback=log_callback,
        )
        results.append(("install", ok, detail))

    script_raw = exec_script.strip() if isinstance(exec_script, str) else ""
    if script_raw and not (stop_event is not None and stop_event.is_set()):
        script_path = Path(script_raw)
        is_ipynb = script_path.suffix.lower() == ".ipynb"
        kind_label = "Notebook (.ipynb)" if is_ipynb else "脚本"
        if not script_path.is_file():
            detail = ssh_helper.append_remediation(
                f"本地{kind_label}不存在: {script_path}",
                context="post_grab",
            )
            grabber.log(
                f"[Post-Grab] {detail}",
                clock=clock,
                level="WARN",
                log_callback=log_callback,
            )
            results.append(("exec", False, detail))
        else:
            timeout_val = max(0.0, float(exec_timeout))
            if is_ipynb:
                grabber.log(
                    f"[Post-Grab] 正在逐单元执行初始化 Notebook {script_path} (colab exec -f, timeout={timeout_val:g}s)...",
                    clock=clock,
                    log_callback=log_callback,
                )
            else:
                grabber.log(
                    f"[Post-Grab] 正在执行初始化脚本 {script_path} (timeout={timeout_val:g}s)...",
                    clock=clock,
                    log_callback=log_callback,
                )
            proc_timeout: float | None = (
                None if timeout_val <= 0.0 else max(30.0, timeout_val + 30.0)
            )
            ok, detail = _run_hook_command(
                colab_bin,
                ["exec", "-s", target, "-f", str(script_path), "--timeout", f"{timeout_val:g}"],
                env,
                global_opts,
                timeout=proc_timeout,
                runner=runner,
                step_label=f"执行初始化{kind_label}",
                stop_event=stop_event,
            )
            grabber.log(
                f"[Post-Grab] exec {'成功' if ok else '失败'}: {detail}",
                clock=clock,
                level="INFO" if ok else "WARN",
                log_callback=log_callback,
            )
            results.append(("exec", ok, detail))

    return results


@dataclass(frozen=True)
class IdleDecision:
    """State-machine decision produced by `IdleGuardEvaluator`."""

    action: str  # "active" | "idle_counting" | "alert" | "stop"
    idle_minutes: float
    threshold_watts: float
    reason: str


class IdleGuardEvaluator:
    """Tracks continuous low-load GPU duration and decides alert/stop actions."""

    def __init__(
        self,
        *,
        hardware: str = "",
        gpu_min_util_pct: float = 5.0,
        power_watts_threshold: float = 0.0,
        alert_after_minutes: float = 5.0,
        stop_after_minutes: float = 10.0,
        auto_stop: bool = False,
    ) -> None:
        self.hardware = hardware
        self.gpu_min_util_pct = float(gpu_min_util_pct)
        self.threshold_watts = (
            float(power_watts_threshold)
            if power_watts_threshold > 0
            else default_idle_watts_for(hardware)
        )
        self.alert_after_minutes = float(alert_after_minutes)
        self.stop_after_minutes = float(stop_after_minutes)
        self.auto_stop = bool(auto_stop)
        self._idle_since: datetime | None = None
        self._alert_sent: bool = False

    def _is_sample_idle(self, sample: TelemetrySample) -> tuple[bool | None, str]:
        util = sample.gpu_util_pct
        power = sample.power_watts
        if util is None and power is None:
            return None, "未能获取 GPU 利用率与功耗读数，暂不计入空载"
        if util is not None and power is not None:
            power_idle = self.threshold_watts <= 0 or power <= self.threshold_watts
            is_idle = util <= self.gpu_min_util_pct and power_idle
            desc = f"利用率 {util:.0f}% / 功耗 {power:.1f}W (阈值 {self.gpu_min_util_pct:g}% / {self.threshold_watts:g}W)"
            return is_idle, desc
        if util is not None:
            is_idle = util <= self.gpu_min_util_pct
            return is_idle, f"利用率 {util:.0f}% (阈值 {self.gpu_min_util_pct:g}%)"
        assert power is not None
        if self.threshold_watts <= 0:
            return None, f"当前功耗 {power:.1f}W，未设置功耗阈值且无利用率读数，暂不计入空载"
        is_idle = power <= self.threshold_watts
        return is_idle, f"功耗 {power:.1f}W (阈值 {self.threshold_watts:g}W)"

    def evaluate(self, sample: TelemetrySample | None, now: datetime) -> IdleDecision:
        """Evaluate one telemetry sample at timestamp `now`."""
        if sample is None:
            self._idle_since = None
            self._alert_sent = False
            return IdleDecision(
                action="active",
                idle_minutes=0.0,
                threshold_watts=self.threshold_watts,
                reason="未能获取 GPU 遥测读数，暂不计入空载",
            )

        is_idle, metric_desc = self._is_sample_idle(sample)
        if is_idle is None:
            self._idle_since = None
            self._alert_sent = False
            return IdleDecision(
                action="active",
                idle_minutes=0.0,
                threshold_watts=self.threshold_watts,
                reason=metric_desc,
            )

        if not is_idle:
            self._idle_since = None
            self._alert_sent = False
            return IdleDecision(
                action="active",
                idle_minutes=0.0,
                threshold_watts=self.threshold_watts,
                reason=f"GPU 负载活跃 ({metric_desc})",
            )

        if self._idle_since is None:
            self._idle_since = now
        idle_minutes = max(0.0, (now - self._idle_since).total_seconds() / 60.0)

        if (
            self.auto_stop
            and self.stop_after_minutes > 0
            and idle_minutes >= self.stop_after_minutes
        ):
            return IdleDecision(
                action="stop",
                idle_minutes=idle_minutes,
                threshold_watts=self.threshold_watts,
                reason=(
                    f"GPU 已连续空载 {idle_minutes:.1f} 分钟 "
                    f"(>= {self.stop_after_minutes:g} 分钟，{metric_desc})，触发自动关机"
                ),
            )

        if (
            self.alert_after_minutes > 0
            and idle_minutes >= self.alert_after_minutes
            and not self._alert_sent
        ):
            self._alert_sent = True
            return IdleDecision(
                action="alert",
                idle_minutes=idle_minutes,
                threshold_watts=self.threshold_watts,
                reason=(
                    f"GPU 已连续空载 {idle_minutes:.1f} 分钟 "
                    f"(>= {self.alert_after_minutes:g} 分钟，{metric_desc})，请注意算力防空烧"
                ),
            )

        return IdleDecision(
            action="idle_counting",
            idle_minutes=idle_minutes,
            threshold_watts=self.threshold_watts,
            reason=f"GPU 低负载空载计时中 ({idle_minutes:.1f} 分钟，{metric_desc})",
        )


def _emit_ops_status(
    status_callback: Callable[[dict[str, object]], None] | None,
    payload: dict[str, object],
) -> None:
    if status_callback is not None:
        status_callback(payload)


def _resolve_bin_for_runner(
    colab_bin: str,
    runner: object,
) -> str | None:
    if runner is subprocess.run:
        return grabber.resolve_colab_bin(colab_bin)
    return colab_bin


def run_idle_guard_loop(
    colab_bin: str,
    session_name: str,
    env: Mapping[str, str],
    global_opts: grabber.GlobalCliOptions | None = None,
    *,
    endpoint: str | None = None,
    hardware: str = "",
    poll_interval_sec: float = 60.0,
    gpu_min_util_pct: float = 5.0,
    power_watts_threshold: float = 0.0,
    alert_after_minutes: float = 5.0,
    stop_after_minutes: float = 10.0,
    auto_stop: bool = False,
    verify_stop_on_server: bool = True,
    allow_orphan_unassign: bool = True,
    initial_delay_sec: float = 0.0,
    max_iterations: int | None = None,
    clock: Callable[[], datetime] = grabber.now_bjt,
    sleep_fn: Callable[[float], None] = time.sleep,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    unassign_fn: Callable[[str, grabber.GlobalCliOptions | None], tuple[bool, str]] | None = None,
    stop_event: threading.Event | None = None,
    log_callback: Callable[[str, str], None] | None = None,
    status_callback: Callable[[dict[str, object]], None] | None = None,
    alert_callback: Callable[[IdleDecision, TelemetrySample | None], None] | None = None,
    proxy_probe_fn: Callable[..., tuple[bool, str, str]] | None = None,
) -> int:
    """Poll GPU telemetry periodically and alert or stop the session on sustained idle."""
    target = session_name.strip() if isinstance(session_name, str) else ""
    if not target or target == "?":
        grabber.log(
            ssh_helper.append_remediation("防空烧守护未启动：会话名无效。", context="idle_guard"),
            clock=clock,
            level="ERROR",
            log_callback=log_callback,
        )
        return 1

    spec = get_hardware_spec(hardware)
    if spec is not None and spec.kind in ("CPU", "TPU"):
        msg = ssh_helper.append_remediation(
            f"{spec.key} ({spec.kind}) 无 nvidia-smi GPU 功耗遥测，跳过防空烧轮询。",
            context="telemetry",
        )
        grabber.log(msg, clock=clock, level="WARN", log_callback=log_callback)
        _emit_ops_status(
            status_callback,
            {"state": "idle_guard_skipped", "session_name": target, "reason": msg},
        )
        return 0

    resolved_bin = _resolve_bin_for_runner(colab_bin, runner)
    if resolved_bin is None:
        grabber.log(
            ssh_helper.append_remediation(
                f"防空烧守护未启动：未找到可执行文件 {colab_bin!r}。",
                context="idle_guard",
            ),
            clock=clock,
            level="ERROR",
            log_callback=log_callback,
        )
        return 1

    evaluator = IdleGuardEvaluator(
        hardware=hardware,
        gpu_min_util_pct=gpu_min_util_pct,
        power_watts_threshold=power_watts_threshold,
        alert_after_minutes=alert_after_minutes,
        stop_after_minutes=stop_after_minutes,
        auto_stop=auto_stop,
    )
    grabber.log(
        f"启动防空烧守护 | 会话={target} | 功耗阈值={evaluator.threshold_watts:g}W | "
        f"利用率阈值={gpu_min_util_pct:g}% | 预警={alert_after_minutes:g}m | "
        f"自动关机={'开启 (' + f'{stop_after_minutes:g}m)' if auto_stop else '关闭'}",
        clock=clock,
        log_callback=log_callback,
    )

    if initial_delay_sec > 0:
        completed_init = grabber.sleep_interruptible(
            float(initial_delay_sec),
            max_chunk=2.0,
            clock=clock,
            sleep_fn=sleep_fn,
            stop_event=stop_event,
        )
        if not completed_init:
            _emit_ops_status(status_callback, {"state": "stopped", "iteration": 0})
            return 0

    iteration = 0
    busy_skip_streak = 0
    while True:
        if stop_event is not None and stop_event.is_set():
            _emit_ops_status(status_callback, {"state": "stopped", "iteration": iteration})
            return 0
        if max_iterations is not None and iteration >= max_iterations:
            _emit_ops_status(status_callback, {"state": "stopped", "iteration": iteration})
            return 0

        iteration += 1
        ok, sample, detail = query_gpu_telemetry(
            resolved_bin,
            target,
            env,
            global_opts,
            clock=clock,
            runner=runner,
            **({"stop_event": stop_event} if stop_event is not None else {}),
            **({"proxy_probe_fn": proxy_probe_fn} if proxy_probe_fn is not None else {}),
        )
        if stop_event is not None and stop_event.is_set():
            _emit_ops_status(status_callback, {"state": "stopped", "iteration": iteration})
            return 0
        is_busy_skip = (not ok) and _is_kernel_busy_detail(detail)
        decision = evaluator.evaluate(sample if ok else None, clock())
        _emit_ops_status(
            status_callback,
            {
                "state": "idle_guard",
                "session_name": target,
                "iteration": iteration,
                "telemetry_ok": ok,
                "kernel_busy": is_busy_skip,
                "sample": sample,
                "decision": decision,
                "detail": detail,
            },
        )

        if is_busy_skip:
            busy_skip_streak += 1
            if busy_skip_streak == 1 or busy_skip_streak % 5 == 0:
                grabber.log(
                    f"[防空烧] {target}: 内核正在运行笔记代码 (BUSY)，SSH 不可用时已跳过内核遥测以免干扰执行（视为活跃，已重置空载计时）。",
                    clock=clock,
                    log_callback=log_callback,
                )
        elif not ok:
            busy_skip_streak = 0
            detail_l = (detail or "").lower()
            is_auth_lost = grabber.has_auth_error(detail)
            is_session_lost = (
                "not found" in detail_l
                or "no active sessions" in detail_l
                or "appears to be lost" in detail_l
            )
            if is_auth_lost or is_session_lost:
                stop_reason = "AUTH_ERROR" if is_auth_lost else "NOT_FOUND"
                stop_hint = (
                    "Colab 认证失效或过期"
                    if is_auth_lost
                    else f"会话 {target} 已释放或不存在"
                )
                stop_msg = ssh_helper.append_remediation(
                    f"[防空烧] {stop_hint}，自动停止防空烧守护: {detail}",
                    detail,
                    context="telemetry",
                )
                grabber.log(
                    stop_msg,
                    clock=clock,
                    level="WARN",
                    log_callback=log_callback,
                )
                _emit_ops_status(
                    status_callback,
                    {
                        "state": "idle_guard_stopped",
                        "session_name": target,
                        "reason": stop_reason,
                        "detail": detail,
                    },
                )
                return 0
            warn_msg = ssh_helper.append_remediation(
                f"[防空烧] {target} 遥测查询失败: {detail}",
                detail,
                context="telemetry",
            )
            grabber.log(
                warn_msg,
                clock=clock,
                level="WARN",
                log_callback=log_callback,
            )
        elif decision.action == "alert":
            busy_skip_streak = 0
            grabber.log(
                f"[防空烧预警] {target}: {decision.reason}",
                clock=clock,
                level="WARN",
                log_callback=log_callback,
            )
            if alert_callback is not None:
                alert_callback(decision, sample)
        elif decision.action == "stop":
            busy_skip_streak = 0
            grabber.log(
                f"[防空烧关机] {target}: {decision.reason}",
                clock=clock,
                level="WARN",
                log_callback=log_callback,
            )
            if alert_callback is not None:
                alert_callback(decision, sample)
            stop_ok, stop_detail = verified_stop_session(
                resolved_bin,
                session_name=target,
                endpoint=endpoint,
                env=env,
                global_opts=global_opts,
                verify_on_server=verify_stop_on_server,
                allow_orphan_unassign=allow_orphan_unassign,
                runner=runner,
                unassign_fn=unassign_fn,
                sleep_fn=sleep_fn,
            )
            if not stop_ok:
                stop_detail = ssh_helper.append_remediation(stop_detail, context="idle_guard")
            grabber.log(
                f"[防空烧关机结果] {target}: {stop_detail}",
                clock=clock,
                level="INFO" if stop_ok else "ERROR",
                log_callback=log_callback,
            )
            _emit_ops_status(
                status_callback,
                {
                    "state": "idle_stopped",
                    "session_name": target,
                    "stop_ok": stop_ok,
                    "detail": stop_detail,
                    "decision": decision,
                },
            )
            return 0 if stop_ok else 1
        elif decision.action == "idle_counting":
            busy_skip_streak = 0
            grabber.log(
                f"[防空烧] {target}: {decision.reason}",
                clock=clock,
                log_callback=log_callback,
            )
        else:
            busy_skip_streak = 0
            grabber.log(
                f"[防空烧] {target}: {detail}",
                clock=clock,
                log_callback=log_callback,
            )

        # Release temporary per-iteration references before sleeping
        sample = None
        decision = None
        detail = ""
        warn_msg = ""

        if max_iterations is not None and iteration >= max_iterations:
            _emit_ops_status(status_callback, {"state": "stopped", "iteration": iteration})
            return 0

        completed = grabber.sleep_interruptible(
            max(0.0, float(poll_interval_sec)),
            max_chunk=5.0,
            clock=clock,
            sleep_fn=sleep_fn,
            stop_event=stop_event,
        )
        if not completed:
            _emit_ops_status(status_callback, {"state": "stopped", "iteration": iteration})
            return 0


def run_keep_alive_loop(
    colab_bin: str,
    session_name: str,
    env: Mapping[str, str],
    global_opts: grabber.GlobalCliOptions | None = None,
    *,
    interval_minutes: float = 15.0,
    timeout: float = 20.0,
    initial_delay_sec: float = 0.0,
    max_iterations: int | None = None,
    clock: Callable[[], datetime] = grabber.now_bjt,
    sleep_fn: Callable[[float], None] = time.sleep,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
    log_callback: Callable[[str, str], None] | None = None,
    status_callback: Callable[[dict[str, object]], None] | None = None,
    alert_callback: Callable[[str], None] | None = None,
    proxy_probe_fn: Callable[..., tuple[bool, str, str]] | None = None,
) -> int:
    """Periodically probe a Colab session to refresh tokens and verify connectivity."""
    target = session_name.strip() if isinstance(session_name, str) else ""
    if not target or target == "?":
        grabber.log(
            ssh_helper.append_remediation("保活心跳未启动：会话名无效。", context="keep_alive"),
            clock=clock,
            level="ERROR",
            log_callback=log_callback,
        )
        return 1

    resolved_bin = _resolve_bin_for_runner(colab_bin, runner)
    if resolved_bin is None:
        grabber.log(
            ssh_helper.append_remediation(
                f"保活心跳未启动：未找到可执行文件 {colab_bin!r}。",
                context="keep_alive",
            ),
            clock=clock,
            level="ERROR",
            log_callback=log_callback,
        )
        return 1

    grabber.log(
        f"启动保活心跳 | 会话={target} | 间隔={interval_minutes:g} 分钟",
        clock=clock,
        log_callback=log_callback,
    )

    if initial_delay_sec > 0:
        completed_init = grabber.sleep_interruptible(
            float(initial_delay_sec),
            max_chunk=2.0,
            clock=clock,
            sleep_fn=sleep_fn,
            stop_event=stop_event,
        )
        if not completed_init:
            _emit_ops_status(status_callback, {"state": "stopped", "iteration": 0})
            return 0

    iteration = 0
    while True:
        if stop_event is not None and stop_event.is_set():
            _emit_ops_status(status_callback, {"state": "stopped", "iteration": iteration})
            return 0
        if max_iterations is not None and iteration >= max_iterations:
            _emit_ops_status(status_callback, {"state": "stopped", "iteration": iteration})
            return 0

        iteration += 1
        result = probe_session_health(
            resolved_bin,
            target,
            env,
            global_opts,
            check_ssh=True,
            prefer_proxy=True,
            timeout=timeout,
            runner=runner,
            **({"stop_event": stop_event} if stop_event is not None else {}),
            **({"proxy_probe_fn": proxy_probe_fn} if proxy_probe_fn is not None else {}),
        )
        if stop_event is not None and stop_event.is_set():
            _emit_ops_status(status_callback, {"state": "stopped", "iteration": iteration})
            return 0
        _emit_ops_status(
            status_callback,
            {
                "state": "keep_alive",
                "session_name": target,
                "iteration": iteration,
                "result": result,
            },
        )

        if not result.status_ok:
            msg = ssh_helper.append_remediation(
                f"[保活心跳] 会话 {target} 状态异常 ({result.kernel_status}): {result.detail}",
                result.detail,
                context="keep_alive",
            )
            grabber.log(msg, clock=clock, level="WARN", log_callback=log_callback)
            if alert_callback is not None:
                alert_callback(msg)
            if result.kernel_status in ("NOT_FOUND", "AUTH_ERROR"):
                _emit_ops_status(
                    status_callback,
                    {"state": "keep_alive_stopped", "session_name": target, "result": result},
                )
                return 1
        elif result.ssh_ok is False:
            msg = ssh_helper.append_remediation(
                f"[保活心跳] 会话 {target} 探针未响应: {result.detail}",
                result.detail,
                context="keep_alive",
            )
            grabber.log(msg, clock=clock, level="WARN", log_callback=log_callback)
            if alert_callback is not None:
                alert_callback(msg)
        else:
            grabber.log(
                f"[保活心跳] {target}: {result.detail}",
                clock=clock,
                log_callback=log_callback,
            )

        # Release temporary per-iteration references before sleeping
        result = None
        msg = ""

        if max_iterations is not None and iteration >= max_iterations:
            _emit_ops_status(status_callback, {"state": "stopped", "iteration": iteration})
            return 0

        completed = grabber.sleep_interruptible(
            max(0.0, float(interval_minutes) * 60.0),
            max_chunk=5.0,
            clock=clock,
            sleep_fn=sleep_fn,
            stop_event=stop_event,
        )
        if not completed:
            _emit_ops_status(status_callback, {"state": "stopped", "iteration": iteration})
            return 0


@dataclass(frozen=True)
class RemoteFileEntry:
    """Single file or directory entry returned by `colab ls`."""

    name: str
    is_dir: bool
    remote_path: str


_COLAB_LS_NOISE_LINES = (
    "a new version of colab cli is available",
    "a new version of google-colab-cli is available",
    "you can run 'colab update",
    "run 'pip install",
    "run 'uv tool install",
    "to silence this check",
)


def _validate_ops_session_name(session_name: str, action_label: str) -> tuple[str | None, str]:
    target = session_name.strip() if isinstance(session_name, str) else ""
    if not target or target == "?":
        return None, ssh_helper.append_remediation(
            f"会话名无效（孤儿会话 [?] 无法{action_label}）",
            context="probe",
        )
    return target, ""


def _build_remote_entry_path(base_remote: str, entry_name: str) -> str:
    clean_base = base_remote.strip()
    if clean_base == "/":
        return f"/{entry_name}"
    trimmed = clean_base.rstrip("/")
    if not trimmed:
        return entry_name
    return f"{trimmed}/{entry_name}"


def list_remote_files(
    colab_bin: str,
    session_name: str,
    env: Mapping[str, str],
    global_opts: grabber.GlobalCliOptions | None = None,
    *,
    remote_path: str = "content",
    timeout: float = 25.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> tuple[bool, list[RemoteFileEntry], str]:
    """List remote files and directories via `colab ls -s <session> <remote_path>`."""
    target, err_msg = _validate_ops_session_name(session_name, "列出远端文件")
    if target is None:
        return False, [], err_msg
    if stop_event is not None and stop_event.is_set():
        return False, [], "列出远端文件已取消"

    clean_remote = (
        remote_path.strip()
        if isinstance(remote_path, str) and remote_path.strip()
        else "content"
    )
    cmd = grabber.build_colab_cmd(
        colab_bin, ["ls", "-s", target, clean_remote], global_opts
    )
    try:
        proc = _exec_ops_command(
            cmd,
            env=env,
            timeout=timeout,
            runner=runner,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired:
        return False, [], ssh_helper.append_remediation(
            f"列出远端文件超时 ({timeout:g}s)",
            context="files",
        )
    except OSError as exc:
        return False, [], ssh_helper.append_remediation(
            f"启动 colab ls 失败: {exc}",
            str(exc),
            context="files",
        )

    if stop_event is not None and stop_event.is_set():
        return False, [], "列出远端文件已取消"

    returncode = proc.returncode
    stdout = grabber.strip_colab_update_banner(_tail_text(proc.stdout))
    stderr = grabber.strip_colab_update_banner(_tail_text(proc.stderr))
    proc = None
    combined = f"{stdout}\n{stderr}"
    summary = grabber._summarize_output(stdout, stderr)
    if returncode != 0:
        return False, [], ssh_helper.append_remediation(
            f"列出远端文件失败 (退出码 {returncode}): {summary}",
            combined,
            context="files",
        )
    if grabber.has_auth_error(combined):
        return False, [], ssh_helper.append_remediation(
            f"Colab 认证失败或已过期: {summary}",
            combined,
            context="files",
        )

    entries: list[RemoteFileEntry] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lowered = line.lower()
        if line.startswith("[colab]") or any(
            noise in lowered for noise in _COLAB_LS_NOISE_LINES
        ):
            continue
        is_dir = line.endswith("/")
        name = line.rstrip("/")
        if not name:
            continue
        entries.append(
            RemoteFileEntry(
                name=name,
                is_dir=is_dir,
                remote_path=_build_remote_entry_path(clean_remote, name),
            )
        )

    detail = (
        f"已列出 {clean_remote}（共 {len(entries)} 项）"
        if entries
        else f"远端目录 {clean_remote} 为空"
    )
    return True, entries, detail


def upload_remote_file(
    colab_bin: str,
    session_name: str,
    local_path: Path | str,
    remote_path: str,
    env: Mapping[str, str],
    global_opts: grabber.GlobalCliOptions | None = None,
    *,
    timeout: float = 120.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> tuple[bool, str]:
    """Upload a local file to the remote Colab session via `colab upload`."""
    target, err_msg = _validate_ops_session_name(session_name, "上传文件")
    if target is None:
        return False, err_msg
    if stop_event is not None and stop_event.is_set():
        return False, "上传远端文件已取消"

    local_str = str(local_path).strip() if local_path is not None else ""
    if not local_str:
        return False, "本地文件路径不能为空"
    src = Path(local_str)
    if not src.is_file():
        return False, f"本地文件不存在: {src}"

    clean_remote = remote_path.strip() if isinstance(remote_path, str) else ""
    if not clean_remote:
        return False, "远端目标路径不能为空"
    if clean_remote.endswith("/"):
        clean_remote = f"{clean_remote}{src.name}"

    cmd = grabber.build_colab_cmd(
        colab_bin, ["upload", "-s", target, str(src), clean_remote], global_opts
    )
    try:
        proc = _exec_ops_command(
            cmd,
            env=env,
            timeout=timeout,
            runner=runner,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired:
        return False, ssh_helper.append_remediation(
            f"上传文件超时 ({timeout:g}s)",
            context="files",
        )
    except OSError as exc:
        return False, ssh_helper.append_remediation(
            f"启动 colab upload 失败: {exc}",
            str(exc),
            context="files",
        )

    if stop_event is not None and stop_event.is_set():
        return False, "上传远端文件已取消"

    returncode = proc.returncode
    stdout = grabber.strip_colab_update_banner(_tail_text(proc.stdout))
    stderr = grabber.strip_colab_update_banner(_tail_text(proc.stderr))
    proc = None
    combined = f"{stdout}\n{stderr}"
    summary = grabber._summarize_output(stdout, stderr)
    if returncode == 0 and not grabber.has_auth_error(combined):
        return True, f"已上传 '{src}' -> '{clean_remote}'"
    return False, ssh_helper.append_remediation(
        f"上传远端文件失败 (退出码 {returncode}): {summary}",
        combined,
        context="files",
    )


def download_remote_file(
    colab_bin: str,
    session_name: str,
    remote_path: str,
    local_path: Path | str,
    env: Mapping[str, str],
    global_opts: grabber.GlobalCliOptions | None = None,
    *,
    timeout: float = 120.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> tuple[bool, str]:
    """Download a remote file from the Colab session via `colab download`."""
    target, err_msg = _validate_ops_session_name(session_name, "下载文件")
    if target is None:
        return False, err_msg
    if stop_event is not None and stop_event.is_set():
        return False, "下载远端文件已取消"

    clean_remote = remote_path.strip() if isinstance(remote_path, str) else ""
    if not clean_remote:
        return False, "远端文件路径不能为空"
    local_str = str(local_path).strip() if local_path is not None else ""
    if not local_str:
        return False, "本地保存路径不能为空"

    dst = Path(local_str)
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"创建本地保存目录失败 ({dst.parent}): {exc}"

    cmd = grabber.build_colab_cmd(
        colab_bin, ["download", "-s", target, clean_remote, str(dst)], global_opts
    )
    try:
        proc = _exec_ops_command(
            cmd,
            env=env,
            timeout=timeout,
            runner=runner,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired:
        return False, ssh_helper.append_remediation(
            f"下载文件超时 ({timeout:g}s)",
            context="files",
        )
    except OSError as exc:
        return False, ssh_helper.append_remediation(
            f"启动 colab download 失败: {exc}",
            str(exc),
            context="files",
        )

    if stop_event is not None and stop_event.is_set():
        return False, "下载远端文件已取消"

    returncode = proc.returncode
    stdout = grabber.strip_colab_update_banner(_tail_text(proc.stdout))
    stderr = grabber.strip_colab_update_banner(_tail_text(proc.stderr))
    proc = None
    combined = f"{stdout}\n{stderr}"
    summary = grabber._summarize_output(stdout, stderr)
    if returncode != 0 or grabber.has_auth_error(combined):
        return False, ssh_helper.append_remediation(
            f"下载远端文件失败 (退出码 {returncode}): {summary}",
            combined,
            context="files",
        )
    if runner is subprocess.run and not dst.is_file():
        return False, f"下载命令已结束但未生成本地文件: {dst}"
    return True, f"已下载 '{clean_remote}' -> '{dst}'"


def remove_remote_file(
    colab_bin: str,
    session_name: str,
    remote_path: str,
    env: Mapping[str, str],
    global_opts: grabber.GlobalCliOptions | None = None,
    *,
    timeout: float = 25.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> tuple[bool, str]:
    """Delete a remote file or directory via `colab rm -s <session> <remote_path>`."""
    target, err_msg = _validate_ops_session_name(session_name, "删除远端文件")
    if target is None:
        return False, err_msg
    if stop_event is not None and stop_event.is_set():
        return False, "删除远端文件已取消"

    clean_remote = remote_path.strip() if isinstance(remote_path, str) else ""
    if not clean_remote:
        return False, "远端路径不能为空"

    cmd = grabber.build_colab_cmd(
        colab_bin, ["rm", "-s", target, clean_remote], global_opts
    )
    try:
        proc = _exec_ops_command(
            cmd,
            env=env,
            timeout=timeout,
            runner=runner,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired:
        return False, ssh_helper.append_remediation(
            f"删除远端文件超时 ({timeout:g}s)",
            context="files",
        )
    except OSError as exc:
        return False, ssh_helper.append_remediation(
            f"启动 colab rm 失败: {exc}",
            str(exc),
            context="files",
        )

    if stop_event is not None and stop_event.is_set():
        return False, "删除远端文件已取消"

    returncode = proc.returncode
    stdout = grabber.strip_colab_update_banner(_tail_text(proc.stdout))
    stderr = grabber.strip_colab_update_banner(_tail_text(proc.stderr))
    proc = None
    combined = f"{stdout}\n{stderr}"
    summary = grabber._summarize_output(stdout, stderr)
    if returncode == 0 and not grabber.has_auth_error(combined):
        return True, f"已删除远端路径 '{clean_remote}'"
    return False, ssh_helper.append_remediation(
        f"删除远端文件失败 (退出码 {returncode}): {summary}",
        combined,
        context="files",
    )


def export_session_log(
    colab_bin: str,
    session_name: str,
    dest_path: Path | str,
    env: Mapping[str, str],
    global_opts: grabber.GlobalCliOptions | None = None,
    *,
    lines: int | None = None,
    event_type: str | None = None,
    timeout: float = 30.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: threading.Event | None = None,
) -> tuple[bool, str]:
    """Export CLI session history via `colab log -s <session> [-n lines] [-t event_type] -o <dest>`."""
    target, err_msg = _validate_ops_session_name(session_name, "导出会话历史")
    if target is None:
        return False, err_msg
    if stop_event is not None and stop_event.is_set():
        return False, "导出会话历史已取消"

    dest_str = str(dest_path).strip() if dest_path is not None else ""
    if not dest_str:
        return False, "导出目标路径不能为空"
    dest = Path(dest_str)

    if lines is not None:
        if isinstance(lines, bool) or not isinstance(lines, int) or lines <= 0:
            return False, "导出行数 lines 必须是大于 0 的整数"

    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"创建导出目录失败 ({dest.parent}): {exc}"

    sub_args = ["log", "-s", target]
    if lines is not None:
        sub_args.extend(["-n", str(lines)])
    if isinstance(event_type, str) and event_type.strip():
        sub_args.extend(["-t", event_type.strip()])
    sub_args.extend(["-o", str(dest)])

    cmd = grabber.build_colab_cmd(colab_bin, sub_args, global_opts)
    try:
        proc = _exec_ops_command(
            cmd,
            env=env,
            timeout=timeout,
            runner=runner,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired:
        return False, ssh_helper.append_remediation(
            f"导出会话历史超时 ({timeout:g}s)",
            context="files",
        )
    except OSError as exc:
        return False, ssh_helper.append_remediation(
            f"启动 colab log 失败: {exc}",
            str(exc),
            context="files",
        )

    if stop_event is not None and stop_event.is_set():
        return False, "导出会话历史已取消"

    returncode = proc.returncode
    stdout = grabber.strip_colab_update_banner(_tail_text(proc.stdout))
    stderr = grabber.strip_colab_update_banner(_tail_text(proc.stderr))
    proc = None
    combined = f"{stdout}\n{stderr}"
    lowered = combined.lower()
    summary = grabber._summarize_output(stdout, stderr)

    if returncode != 0:
        return False, ssh_helper.append_remediation(
            f"导出会话历史失败 (退出码 {returncode}): {summary}",
            combined,
            context="files",
        )
    if "no history found" in lowered:
        return (
            False,
            "当前会话暂无 colab exec 执行历史记录（网页直接运行不写入 CLI 历史）",
        )
    if "unsupported export format" in lowered:
        return (
            False,
            f"不支持的日志导出格式 '{dest.suffix}'（仅支持 .ipynb / .md / .txt / .jsonl）",
        )
    if runner is subprocess.run and not dest.is_file():
        return (
            False,
            "当前会话暂无 colab exec 执行历史记录（网页直接运行不写入 CLI 历史）",
        )
    if dest.is_file() and dest.suffix.lower() in (".txt", ".md"):
        try:
            raw_exported = dest.read_text(encoding="utf-8", errors="replace")
            stripped_exported = raw_exported.lstrip()
            is_json_text = False
            if stripped_exported.startswith(("{", "[")):
                first_line = next(
                    (ln.strip() for ln in stripped_exported.splitlines() if ln.strip()), ""
                )
                for candidate in (stripped_exported, first_line):
                    if not candidate:
                        continue
                    try:
                        json.loads(candidate)
                        is_json_text = True
                        break
                    except (ValueError, json.JSONDecodeError):
                        pass
            if not is_json_text:
                cleaned_exported = grabber.strip_colab_update_banner(raw_exported)
                if cleaned_exported != raw_exported:
                    final_exported = (
                        f"{cleaned_exported}\n"
                        if cleaned_exported and raw_exported.endswith("\n")
                        else cleaned_exported
                    )
                    dest.write_text(final_exported, encoding="utf-8")
        except OSError:
            pass
    return True, f"已导出会话 {target} 历史记录 -> {dest}"
