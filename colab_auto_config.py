"""Configuration model, presets, persistence, validation, and CLI builder for colab-auto.

Pure Python standard library module (must not import tkinter) so CLI scripts,
unit tests, and headless tools can import and use it independently.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

ALL_ACCELERATORS: tuple[str, ...] = ("L4", "A100", "G4", "T4", "H100", "V5E1", "V6E1")
GPU_ACCELERATORS: tuple[str, ...] = ("L4", "A100", "G4", "T4", "H100")
TPU_ACCELERATORS: tuple[str, ...] = ("V5E1", "V6E1")

ACCELERATOR_LABELS: dict[str, str] = {
    "L4": "L4 (GPU · 22.5GB 均衡主力)",
    "A100": "A100 (GPU · 40GB/80GB 高算力)",
    "G4": "G4 (GPU · 新一代 GPU)",
    "T4": "T4 (GPU · 基础入门)",
    "H100": "H100 (GPU · 80GB 旗舰)",
    "V5E1": "V5E1 (TPU · v5e-1)",
    "V6E1": "V6E1 (TPU · v6e-1)",
}

WEBHOOK_PROVIDER_LABELS: dict[str, str] = {
    "auto": "自动识别 URL",
    "feishu": "飞书 / Lark",
    "dingtalk": "钉钉机器人",
    "wecom": "企业微信",
    "discord": "Discord Webhook",
    "ntfy": "ntfy.sh",
    "bark": "Bark (iOS)",
    "telegram": "Telegram Bot",
    "generic": "通用 JSON Webhook",
}

SOUND_MODE_LABELS: dict[str, str] = {
    "chime": "三音阶提示音",
    "beep": "单次短蜂鸣",
    "urgent": "紧急双连响",
}

THEME_LABELS: dict[str, str] = {
    "light": "浅色现代",
    "dark": "深色护眼",
}

AUTO_RUN_MODE_LABELS: dict[str, str] = {
    "kernel": "内核直接执行 .ipynb（推荐，免插件）",
    "browser_script": "浏览器油猴脚本触发全部运行（网页 UI）",
    "both": "双重模式（内核执行 + 网页标记）",
}

AUTO_RUN_CELL_SCOPE_LABELS: dict[str, str] = {
    "all": "默认全部单元（跳过标记单元）",
    "selected": "仅运行指定单元",
}

ANTI_FLAG_PROFILES: dict[str, dict[str, object]] = {
    "稳健防风控(推荐)": {
        "anti_flag_guard": True,
        "poll_jitter_sec": 5.0,
        "inter_gpu_delay_sec": 2.5,
        "adaptive_backoff": True,
        "max_backoff_sec": 300.0,
        "gpu_cooldown_sec": 300.0,
        "max_attempts_per_hour": 60,
    },
    "均衡模式": {
        "anti_flag_guard": True,
        "poll_jitter_sec": 3.0,
        "inter_gpu_delay_sec": 1.2,
        "adaptive_backoff": True,
        "max_backoff_sec": 180.0,
        "gpu_cooldown_sec": 180.0,
        "max_attempts_per_hour": 100,
    },
    "标准快速": {
        "anti_flag_guard": False,
        "poll_jitter_sec": 0.0,
        "inter_gpu_delay_sec": 0.0,
        "adaptive_backoff": False,
        "max_backoff_sec": 60.0,
        "gpu_cooldown_sec": 60.0,
        "max_attempts_per_hour": 180,
    },
}

WINDOW_PRESETS: list[tuple[str, str]] = [
    ("早晚峰 6-11,14-20", "6-11,14-20"),
    ("全天 0-24", "0-24"),
    ("夜间 0-6,22-24", "0-6,22-24"),
    ("白天 8-20", "8-20"),
]

BUILTIN_PRESETS: dict[str, dict[str, object]] = {
    "默认策略 (L4→A100→G4)": {
        "selected_accelerators": ["L4", "A100", "G4"],
        "available_order": list(ALL_ACCELERATORS),
        "skip_occupied": True,
        "high_mem": False,
        "target_count": 1,
        "enable_windows": True,
        "windows_spec": "6-11,14-20",
        "interval": 30.0,
        "assign_retries": 0,
    },
    "A100/H100 高内存专抢": {
        "selected_accelerators": ["H100", "A100"],
        "available_order": ["H100", "A100", "L4", "G4", "T4", "V5E1", "V6E1"],
        "skip_occupied": True,
        "high_mem": True,
        "target_count": 1,
        "enable_windows": True,
        "windows_spec": "6-11,14-20",
        "interval": 30.0,
        "assign_retries": 0,
    },
    "全天 24h 捡漏": {
        "selected_accelerators": ["L4", "A100", "G4", "T4"],
        "available_order": ["L4", "A100", "G4", "T4", "H100", "V5E1", "V6E1"],
        "skip_occupied": True,
        "high_mem": False,
        "target_count": 1,
        "enable_windows": False,
        "windows_spec": "0-24",
        "interval": 30.0,
        "assign_retries": 0,
    },
    "TPU 专项 (V5E1→V6E1)": {
        "selected_accelerators": ["V5E1", "V6E1"],
        "available_order": ["V5E1", "V6E1", "L4", "A100", "G4", "T4", "H100"],
        "skip_occupied": True,
        "high_mem": False,
        "target_count": 1,
        "enable_windows": True,
        "windows_spec": "6-11,14-20",
        "interval": 30.0,
        "assign_retries": 0,
    },
}

DEFAULT_NOTIFY_TITLE_TEMPLATE = "Colab 抢卡成功：{gpu}"
DEFAULT_VOICE_TEXT_TEMPLATE = "Colab 抢卡成功，型号 {gpu}"
DEFAULT_DRIVE_MOUNT_PATH = "/content/drive"
DEFAULT_CONFIG_PATH: Path = Path(__file__).resolve().parent / "colab_auto_config.json"
DEFAULT_PROFILES_DIR: Path = Path(__file__).resolve().parent / "profiles"

_VALID_ACCELERATORS_SET = frozenset(ALL_ACCELERATORS)
_VALID_AUTH_MODES = ("", "oauth2", "adc")
_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")
_INVALID_PROFILE_CHARS = frozenset('<>:"|?*')
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{idx}" for idx in range(1, 10)),
        *(f"LPT{idx}" for idx in range(1, 10)),
    }
)


@dataclass
class GrabberConfig:
    """Persistent configuration for the colab-auto grabber and GUI."""

    # 策略
    selected_accelerators: list[str] = field(default_factory=lambda: ["L4", "A100", "G4"])
    available_order: list[str] = field(default_factory=lambda: list(ALL_ACCELERATORS))
    skip_occupied: bool = True
    high_mem: bool = False
    target_count: int = 1
    session_prefix: str = ""

    # 时段与轮询
    enable_windows: bool = True
    windows_spec: str = "6-11,14-20"
    interval: float = 30.0
    assign_retries: int = 0
    retry_backoff: float = 10.0
    request_timeout: str = ""
    subprocess_timeout: float = 150.0

    # 连接
    open_browser: bool = True
    copy_url: bool = True
    notebook_url: str = ""
    saved_notebooks: list[str] = field(default_factory=list)
    bind_notebook_session: bool = True
    colab_authuser: str = ""

    # 通知
    desktop_notify: bool = True
    sound: bool = True
    sound_mode: str = "chime"
    popup_alert: bool = True
    enable_webhook: bool = False
    webhook_provider: str = "auto"
    webhook_url: str = ""
    telegram_chat_id: str = ""
    enable_notify_cmd: bool = False
    notify_cmd: str = ""
    notify_title_template: str = DEFAULT_NOTIFY_TITLE_TEMPLATE

    # 高级 CLI
    colab_bin: str = "colab"
    auth_mode: str = ""
    config_path: str = ""

    # 个性化
    theme: str = "light"
    always_on_top: bool = False
    log_font_size: int = 10
    auto_scroll_log: bool = True
    max_log_lines: int = 1000
    auto_refresh_sessions: bool = True
    confirm_before_stop_session: bool = True

    # 命名配置
    active_profile_name: str = ""

    # 策略与可靠性
    reuse_existing: bool = False
    reconcile_on_retryable_error: bool = False
    reconcile_delay_sec: float = 3.0
    poll_jitter_sec: float = 0.0
    allow_cpu_fallback: bool = False
    verify_stop_on_server: bool = True
    allow_orphan_unassign: bool = True

    # 语音与成本预警
    voice_notify: bool = False
    voice_text_template: str = DEFAULT_VOICE_TEXT_TEMPLATE
    warn_high_burn_rate: bool = False
    low_ccu_warn_threshold: float = 10.0

    # 保活心跳与算力防空烧
    enable_keep_alive: bool = False
    keep_alive_interval_min: float = 15.0
    enable_idle_guard: bool = False
    idle_poll_interval_sec: float = 60.0
    idle_gpu_util_pct: float = 5.0
    idle_power_watts: float = 0.0
    idle_alert_minutes: float = 5.0
    idle_stop_minutes: float = 10.0
    idle_auto_stop: bool = False

    # 抢卡后自动化流水线
    post_grab_mount_drive: bool = False
    drive_mount_path: str = DEFAULT_DRIVE_MOUNT_PATH
    post_grab_install_packages: str = ""
    post_grab_exec_script: str = ""
    post_grab_exec_timeout: float = 300.0

    # 自动运行笔记本
    auto_run_notebook: bool = False
    auto_run_mode: str = "kernel"
    auto_run_notebook_path: str = ""
    auto_run_timeout: float = 300.0
    auto_run_cell_scope: str = "all"
    auto_run_cells: str = ""

    # 防风控与节流退避
    anti_flag_guard: bool = True
    inter_gpu_delay_sec: float = 2.5
    adaptive_backoff: bool = True
    max_backoff_sec: float = 300.0
    gpu_cooldown_sec: float = 300.0
    max_attempts_per_hour: int = 60

    # 断连恢复与自动运行容错
    auto_regrab_on_disconnect: bool = False
    auto_run_continue_on_error: bool = False
    auto_run_debug_window: bool = True


def _dedup_preserve(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _strip_path_quotes(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        cleaned = cleaned[1:-1].strip()
    return cleaned


def _is_valid_http_url(url: str) -> bool:
    raw = url.strip()
    if not raw or any(ch.isspace() for ch in raw):
        return False
    parts = urlsplit(raw)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _is_int_value(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def normalize_config(cfg: GrabberConfig) -> GrabberConfig:
    """Return a cleaned copy of `cfg` with normalized orders and deduplicated lists."""
    raw_order = cfg.available_order if isinstance(cfg.available_order, Sequence) and not isinstance(cfg.available_order, (str, bytes)) else []
    cleaned_order: list[str] = []
    for item in raw_order:
        if not isinstance(item, str):
            continue
        upper = item.strip().upper()
        if upper in _VALID_ACCELERATORS_SET and upper not in cleaned_order:
            cleaned_order.append(upper)
    for accel in ALL_ACCELERATORS:
        if accel not in cleaned_order:
            cleaned_order.append(accel)

    order_rank = {accel: idx for idx, accel in enumerate(cleaned_order)}

    raw_selected = cfg.selected_accelerators if isinstance(cfg.selected_accelerators, Sequence) and not isinstance(cfg.selected_accelerators, (str, bytes)) else []
    selected_set: set[str] = set()
    for item in raw_selected:
        if not isinstance(item, str):
            continue
        upper = item.strip().upper()
        if upper in _VALID_ACCELERATORS_SET:
            selected_set.add(upper)
    cleaned_selected = sorted(selected_set, key=lambda accel: order_rank[accel])

    raw_notebooks = cfg.saved_notebooks if isinstance(cfg.saved_notebooks, Sequence) and not isinstance(cfg.saved_notebooks, (str, bytes)) else []
    cleaned_notebooks = _dedup_preserve(
        [item.strip() for item in raw_notebooks if isinstance(item, str) and item.strip()]
    )

    colab_bin = cfg.colab_bin.strip() if isinstance(cfg.colab_bin, str) else "colab"
    if not colab_bin:
        colab_bin = "colab"

    voice_text_template = (
        cfg.voice_text_template.strip() if isinstance(cfg.voice_text_template, str) else ""
    ) or DEFAULT_VOICE_TEXT_TEMPLATE
    drive_mount_path = (
        cfg.drive_mount_path.strip() if isinstance(cfg.drive_mount_path, str) else ""
    ) or DEFAULT_DRIVE_MOUNT_PATH
    raw_cell_scope = (
        cfg.auto_run_cell_scope.strip().lower()
        if isinstance(cfg.auto_run_cell_scope, str)
        else "all"
    )
    auto_run_cell_scope = (
        raw_cell_scope if raw_cell_scope in AUTO_RUN_CELL_SCOPE_LABELS else "all"
    )
    auto_run_cells = (
        cfg.auto_run_cells.strip()
        if isinstance(cfg.auto_run_cells, str)
        else ""
    )

    return replace(
        cfg,
        selected_accelerators=cleaned_selected,
        available_order=cleaned_order,
        session_prefix=cfg.session_prefix.strip() if isinstance(cfg.session_prefix, str) else "",
        windows_spec=cfg.windows_spec.strip() if isinstance(cfg.windows_spec, str) else "",
        request_timeout=cfg.request_timeout.strip() if isinstance(cfg.request_timeout, str) else "",
        notebook_url=cfg.notebook_url.strip() if isinstance(cfg.notebook_url, str) else "",
        saved_notebooks=cleaned_notebooks,
        bind_notebook_session=bool(cfg.bind_notebook_session),
        colab_authuser=cfg.colab_authuser.strip() if isinstance(cfg.colab_authuser, str) else "",
        sound_mode=cfg.sound_mode.strip().lower() if isinstance(cfg.sound_mode, str) else "chime",
        webhook_provider=cfg.webhook_provider.strip().lower() if isinstance(cfg.webhook_provider, str) else "auto",
        webhook_url=cfg.webhook_url.strip() if isinstance(cfg.webhook_url, str) else "",
        telegram_chat_id=cfg.telegram_chat_id.strip() if isinstance(cfg.telegram_chat_id, str) else "",
        notify_cmd=cfg.notify_cmd.strip() if isinstance(cfg.notify_cmd, str) else "",
        notify_title_template=cfg.notify_title_template.strip() if isinstance(cfg.notify_title_template, str) else DEFAULT_NOTIFY_TITLE_TEMPLATE,
        colab_bin=colab_bin,
        auth_mode=cfg.auth_mode.strip().lower() if isinstance(cfg.auth_mode, str) else "",
        config_path=cfg.config_path.strip() if isinstance(cfg.config_path, str) else "",
        theme=cfg.theme.strip().lower() if isinstance(cfg.theme, str) else "light",
        active_profile_name=(
            cfg.active_profile_name.strip() if isinstance(cfg.active_profile_name, str) else ""
        ),
        voice_text_template=voice_text_template,
        drive_mount_path=drive_mount_path,
        post_grab_install_packages=(
            cfg.post_grab_install_packages.strip()
            if isinstance(cfg.post_grab_install_packages, str)
            else ""
        ),
        post_grab_exec_script=(
            cfg.post_grab_exec_script.strip()
            if isinstance(cfg.post_grab_exec_script, str)
            else ""
        ),
        auto_run_notebook=bool(cfg.auto_run_notebook),
        auto_run_mode=(
            cfg.auto_run_mode.strip().lower()
            if isinstance(cfg.auto_run_mode, str) and cfg.auto_run_mode.strip()
            else "kernel"
        ),
        auto_run_notebook_path=_strip_path_quotes(cfg.auto_run_notebook_path),
        auto_run_cell_scope=auto_run_cell_scope,
        auto_run_cells=auto_run_cells,
        anti_flag_guard=bool(cfg.anti_flag_guard),
        adaptive_backoff=bool(cfg.adaptive_backoff),
        auto_regrab_on_disconnect=bool(cfg.auto_regrab_on_disconnect),
        auto_run_continue_on_error=bool(cfg.auto_run_continue_on_error),
        auto_run_debug_window=bool(cfg.auto_run_debug_window),
    )


def config_to_dict(cfg: GrabberConfig) -> dict[str, object]:
    """Serialize `cfg` to a plain JSON-compatible dict."""
    cleaned = normalize_config(cfg)
    result: dict[str, object] = {}
    for f in fields(GrabberConfig):
        val = getattr(cleaned, f.name)
        result[f.name] = list(val) if isinstance(val, list) else val
    return result


def _coerce_field(name: str, raw: object, default_value: Any) -> Any:
    if isinstance(default_value, bool):
        return raw if isinstance(raw, bool) else default_value
    if isinstance(default_value, int):
        return raw if _is_int_value(raw) else default_value
    if isinstance(default_value, float):
        return float(raw) if _is_finite_number(raw) else default_value
    if isinstance(default_value, str):
        return raw if isinstance(raw, str) else default_value
    if isinstance(default_value, list):
        if not isinstance(raw, (list, tuple)):
            return list(default_value)
        if len(raw) > 0 and not any(isinstance(item, str) for item in raw):
            return list(default_value)
        return [item for item in raw if isinstance(item, str)]
    return default_value


def config_from_dict(data: Mapping[str, object]) -> GrabberConfig:
    """Deserialize a mapping into a normalized `GrabberConfig` with safe fallbacks."""
    defaults = GrabberConfig()
    if not isinstance(data, Mapping):
        return defaults

    kwargs: dict[str, Any] = {}
    for f in fields(GrabberConfig):
        default_val = getattr(defaults, f.name)
        if f.name in data:
            kwargs[f.name] = _coerce_field(f.name, data[f.name], default_val)
        else:
            kwargs[f.name] = list(default_val) if isinstance(default_val, list) else default_val

    return normalize_config(GrabberConfig(**kwargs))


def load_config(path: Path | str = DEFAULT_CONFIG_PATH) -> GrabberConfig:
    """Load `GrabberConfig` from JSON, returning defaults if missing or corrupted."""
    target = Path(path)
    try:
        raw_text = target.read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return GrabberConfig()

    if not isinstance(parsed, Mapping):
        return GrabberConfig()
    return config_from_dict(parsed)


def save_config(cfg: GrabberConfig, path: Path | str = DEFAULT_CONFIG_PATH) -> None:
    """Atomically write `cfg` as UTF-8 JSON (indent=2) via temp file + `os.replace`."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(config_to_dict(cfg), ensure_ascii=False, indent=2) + "\n"

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def sanitize_profile_name(name: str) -> str:
    """Validate and clean a named profile identifier for safe cross-platform filenames."""
    if not isinstance(name, str):
        raise ValueError("配置名称必须是字符串")

    clean = name.strip()
    if not clean:
        raise ValueError("配置名称不能为空")
    if len(clean) > 64:
        raise ValueError("配置名称长度不能超过 64 个字符")
    if ".." in clean:
        raise ValueError("配置名称不能包含 '..'")
    if "/" in clean or "\\" in clean:
        raise ValueError("配置名称不能包含路径分隔符 '/' 或 '\\'")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        raise ValueError("配置名称不能包含控制字符")

    bad_chars = [ch for ch in clean if ch in _INVALID_PROFILE_CHARS]
    if bad_chars:
        raise ValueError(f"配置名称不能包含非法文件名字符: {''.join(_dedup_preserve(bad_chars))}")
    if clean.endswith((".", " ")):
        raise ValueError("配置名称不能以点号 '.' 或空格结尾")

    base_part = clean.split(".", 1)[0].upper()
    if base_part in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"配置名称不能使用系统保留名称 '{clean}'")

    return clean


def profile_path_for(name: str, profiles_dir: Path | str = DEFAULT_PROFILES_DIR) -> Path:
    """Return the JSON file path for a validated named profile."""
    clean = sanitize_profile_name(name)
    return Path(profiles_dir) / f"{clean}.json"


def list_saved_profiles(profiles_dir: Path | str = DEFAULT_PROFILES_DIR) -> list[str]:
    """Return sorted profile names from valid JSON files in `profiles_dir`."""
    directory = Path(profiles_dir)
    if not directory.is_dir():
        return []

    names: list[str] = []
    for entry in directory.iterdir():
        if not entry.is_file() or entry.suffix.lower() != ".json":
            continue
        try:
            clean = sanitize_profile_name(entry.stem)
        except ValueError:
            continue
        if clean == entry.stem:
            names.append(clean)
    return sorted(names)


def save_named_profile(
    cfg: GrabberConfig,
    name: str,
    *,
    profiles_dir: Path | str = DEFAULT_PROFILES_DIR,
    overwrite: bool = True,
) -> Path:
    """Atomically save `cfg` under a sanitized profile name and return the saved file path."""
    clean = sanitize_profile_name(name)
    target = profile_path_for(clean, profiles_dir=profiles_dir)
    if not overwrite and target.exists():
        raise FileExistsError(f"配置 '{clean}' 已存在")

    save_config(replace(cfg, active_profile_name=clean), target)
    return target


def load_named_profile(
    name: str,
    *,
    profiles_dir: Path | str = DEFAULT_PROFILES_DIR,
) -> GrabberConfig:
    """Strictly check existence and load a named profile with resilient deserialization."""
    clean = sanitize_profile_name(name)
    target = profile_path_for(clean, profiles_dir=profiles_dir)
    if not target.is_file():
        raise FileNotFoundError(f"未找到配置 '{clean}'")

    loaded = load_config(target)
    return replace(loaded, active_profile_name=clean)


def delete_named_profile(
    name: str,
    *,
    profiles_dir: Path | str = DEFAULT_PROFILES_DIR,
) -> bool:
    """Delete a named profile file if present; return True if deleted else False."""
    clean = sanitize_profile_name(name)
    target = profile_path_for(clean, profiles_dir=profiles_dir)
    if not target.is_file():
        return False

    target.unlink()
    return True


def rename_named_profile(
    old_name: str,
    new_name: str,
    *,
    profiles_dir: Path | str = DEFAULT_PROFILES_DIR,
) -> Path:
    """Rename an existing named profile, updating `active_profile_name` and handling case-only renames."""
    old_clean = sanitize_profile_name(old_name)
    new_clean = sanitize_profile_name(new_name)
    old_path = profile_path_for(old_clean, profiles_dir=profiles_dir)
    new_path = profile_path_for(new_clean, profiles_dir=profiles_dir)

    if not old_path.is_file():
        raise FileNotFoundError(f"未找到配置 '{old_clean}'")

    same_file = False
    if new_path.exists():
        try:
            same_file = os.path.samefile(old_path, new_path)
        except OSError:
            same_file = False

    if new_clean != old_clean and new_path.exists() and not same_file:
        raise FileExistsError(f"配置 '{new_clean}' 已存在")

    loaded = load_named_profile(old_clean, profiles_dir=profiles_dir)
    saved_path = save_named_profile(loaded, new_clean, profiles_dir=profiles_dir, overwrite=True)
    if not same_file and old_path.exists():
        old_path.unlink()
    return saved_path


def apply_preset(cfg: GrabberConfig, preset_name: str) -> GrabberConfig:
    """Apply a built-in strategy preset while preserving user personalization settings."""
    if preset_name not in BUILTIN_PRESETS:
        raise KeyError(f"Unknown preset: {preset_name!r}")

    preset = BUILTIN_PRESETS[preset_name]
    updates: dict[str, Any] = {
        key: list(value) if isinstance(value, list) else value
        for key, value in preset.items()
    }
    return normalize_config(replace(cfg, **updates))


def apply_anti_flag_profile(cfg: GrabberConfig, profile_name: str) -> GrabberConfig:
    """Apply an anti-flag guard profile while preserving strategy and user settings."""
    if profile_name not in ANTI_FLAG_PROFILES:
        raise KeyError(f"Unknown anti-flag profile: {profile_name!r}")

    profile = ANTI_FLAG_PROFILES[profile_name]
    updates: dict[str, Any] = {
        key: list(value) if isinstance(value, list) else value
        for key, value in profile.items()
    }
    return normalize_config(replace(cfg, **updates))


def validate_windows_spec(spec: str) -> list[tuple[int, int]]:
    """Validate and parse Beijing Time window spec like '6-11,14-20'."""
    if not isinstance(spec, str):
        raise ValueError("运行窗口必须是字符串")

    windows: list[tuple[int, int]] = []
    for raw in spec.split(","):
        part = raw.strip()
        if not part:
            continue
        if "-" not in part:
            raise ValueError(f"无效窗口 {part!r}，格式应为 start-end（例如 6-11）")
        start_s, end_s = part.split("-", 1)
        start_clean = start_s.strip()
        end_clean = end_s.strip()
        if not _ASCII_DIGITS_RE.match(start_clean) or not _ASCII_DIGITS_RE.match(end_clean):
            raise ValueError(f"窗口 {part!r} 的小时必须是整数")
        start = int(start_clean)
        end = int(end_clean)
        if not (0 <= start < end <= 24):
            raise ValueError(f"窗口 {part!r} 必须满足 0 <= start < end <= 24")
        windows.append((start, end))

    if not windows:
        raise ValueError("运行窗口不能为空")
    return sorted(windows)


def parse_auto_run_cells_spec(spec: str) -> list[int]:
    """Parse and validate 1-based notebook code cell indices/ranges like '1, 3-4'."""
    if not isinstance(spec, str):
        raise ValueError("自动运行单元编号必须是字符串")

    normalized = spec.replace("，", ",").strip()
    if not normalized:
        return []

    selected: set[int] = set()
    for raw in normalized.split(","):
        part = raw.strip()
        if not part:
            continue
        if "-" in part:
            bounds = part.split("-")
            if len(bounds) != 2:
                raise ValueError(
                    f"无效单元范围 {part!r}，格式应为 N 或 START-END（例如 1 或 1-3）"
                )
            start_clean = bounds[0].strip()
            end_clean = bounds[1].strip()
            if not start_clean or not end_clean:
                raise ValueError(
                    f"单元范围 {part!r} 缺少起止编号，格式应为 N 或 START-END（例如 1 或 1-3）"
                )
            if not _ASCII_DIGITS_RE.fullmatch(start_clean) or not _ASCII_DIGITS_RE.fullmatch(end_clean):
                raise ValueError(f"单元范围 {part!r} 的编号必须是正整数（例如 1-3）")
            start = int(start_clean)
            end = int(end_clean)
            if start < 1 or end < 1:
                raise ValueError(f"单元范围 {part!r} 的编号必须大于等于 1")
            if start > end:
                raise ValueError(
                    f"单元范围 {part!r} 无效：起始编号 {start} 不能大于结束编号 {end}"
                )
            selected.update(range(start, end + 1))
        else:
            if not _ASCII_DIGITS_RE.fullmatch(part):
                raise ValueError(
                    f"无效单元编号 {part!r}，请输入正整数或范围（例如 1、1,2 或 1-3）"
                )
            cell_idx = int(part)
            if cell_idx < 1:
                raise ValueError(f"单元编号 {part!r} 必须为大于等于 1 的正整数")
            selected.add(cell_idx)

    if not selected:
        raise ValueError("自动运行单元编号格式无效，不能仅包含分隔符")

    return sorted(selected)


def validate_config(cfg: GrabberConfig) -> list[str]:
    """Validate `cfg` and return a list of human-readable error strings (empty means valid)."""
    errors: list[str] = []

    raw_selected = (
        cfg.selected_accelerators
        if isinstance(cfg.selected_accelerators, Sequence)
        and not isinstance(cfg.selected_accelerators, (str, bytes))
        else []
    )
    cleaned_selected = [
        item.strip().upper()
        for item in raw_selected
        if isinstance(item, str) and item.strip()
    ]
    invalid_accels = [item for item in cleaned_selected if item not in _VALID_ACCELERATORS_SET]
    valid_accels = [item for item in cleaned_selected if item in _VALID_ACCELERATORS_SET]
    if invalid_accels:
        errors.append(f"包含不支持的加速器型号: {', '.join(_dedup_preserve(invalid_accels))}")
    if not valid_accels:
        errors.append("至少需要选择 1 个加速器型号")

    if cfg.enable_windows:
        try:
            validate_windows_spec(cfg.windows_spec)
        except ValueError as exc:
            errors.append(str(exc))

    if not _is_finite_number(cfg.interval) or float(cfg.interval) <= 0:
        errors.append("轮询间隔 (interval) 必须大于 0")

    if not _is_int_value(cfg.assign_retries) or cfg.assign_retries < 0:
        errors.append("分配重试次数 (assign_retries) 必须为 >= 0 的整数")

    if not _is_finite_number(cfg.retry_backoff) or float(cfg.retry_backoff) < 0:
        errors.append("重试退避时间 (retry_backoff) 必须 >= 0")

    if not _is_finite_number(cfg.subprocess_timeout) or float(cfg.subprocess_timeout) <= 0:
        errors.append("子进程超时 (subprocess_timeout) 必须大于 0")

    if not _is_int_value(cfg.target_count) or cfg.target_count < 1:
        errors.append("目标抢卡数量 (target_count) 必须为 >= 1 的整数")

    req_timeout = cfg.request_timeout.strip() if isinstance(cfg.request_timeout, str) else ""
    if req_timeout:
        try:
            parsed_timeout = float(req_timeout)
        except ValueError:
            errors.append("请求超时 (request_timeout) 必须是大于 0 的数字")
        else:
            if not math.isfinite(parsed_timeout) or parsed_timeout <= 0:
                errors.append("请求超时 (request_timeout) 必须大于 0")

    nb_url = cfg.notebook_url.strip() if isinstance(cfg.notebook_url, str) else ""
    if nb_url and not _is_valid_http_url(nb_url):
        errors.append("Notebook URL 必须以 http:// 或 https:// 开头并包含有效域名")

    authuser_val = cfg.colab_authuser.strip() if isinstance(cfg.colab_authuser, str) else ""
    if authuser_val and not _ASCII_DIGITS_RE.fullmatch(authuser_val):
        errors.append("Google 账号索引 (colab_authuser) 必须为非负整数（如 0、1）或留空")

    if cfg.enable_webhook:
        webhook_url = cfg.webhook_url.strip() if isinstance(cfg.webhook_url, str) else ""
        if not webhook_url or not _is_valid_http_url(webhook_url):
            errors.append("启用 Webhook 时，Webhook URL 必须为合法的 http:// 或 https:// 地址")
        if cfg.webhook_provider == "telegram" or "api.telegram.org" in webhook_url.lower():
            chat_id = cfg.telegram_chat_id.strip() if isinstance(cfg.telegram_chat_id, str) else ""
            if not chat_id:
                errors.append("使用 Telegram Webhook 时，Telegram Chat ID 不能为空")

    if cfg.sound_mode not in SOUND_MODE_LABELS:
        errors.append(f"无效提示音模式: {cfg.sound_mode!r}")

    if cfg.webhook_provider not in WEBHOOK_PROVIDER_LABELS:
        errors.append(f"无效 Webhook 提供商: {cfg.webhook_provider!r}")

    if cfg.theme not in THEME_LABELS:
        errors.append(f"无效主题: {cfg.theme!r}")

    if cfg.auth_mode not in _VALID_AUTH_MODES:
        errors.append(f"无效认证模式: {cfg.auth_mode!r}（仅支持空值、oauth2 或 adc）")

    if not _is_int_value(cfg.log_font_size) or not (8 <= cfg.log_font_size <= 20):
        errors.append("日志字号 (log_font_size) 必须在 8 到 20 之间")

    if not _is_int_value(cfg.max_log_lines) or not (100 <= cfg.max_log_lines <= 20000):
        errors.append("最大日志行数 (max_log_lines) 必须在 100 到 20000 之间")

    if not _is_finite_number(cfg.reconcile_delay_sec) or float(cfg.reconcile_delay_sec) < 0:
        errors.append("重试核对延迟 (reconcile_delay_sec) 必须 >= 0")

    if not _is_finite_number(cfg.poll_jitter_sec) or float(cfg.poll_jitter_sec) < 0:
        errors.append("轮询随机抖动 (poll_jitter_sec) 必须 >= 0")

    if not _is_finite_number(cfg.low_ccu_warn_threshold) or float(cfg.low_ccu_warn_threshold) < 0:
        errors.append("低算力点预警阈值 (low_ccu_warn_threshold) 必须 >= 0")

    if not _is_finite_number(cfg.keep_alive_interval_min) or float(cfg.keep_alive_interval_min) < 1:
        errors.append("保活心跳间隔 (keep_alive_interval_min) 必须 >= 1 分钟")

    if not _is_finite_number(cfg.idle_poll_interval_sec) or float(cfg.idle_poll_interval_sec) < 5:
        errors.append("防空烧检测间隔 (idle_poll_interval_sec) 必须 >= 5 秒")

    if not _is_finite_number(cfg.idle_gpu_util_pct) or not (0 <= float(cfg.idle_gpu_util_pct) <= 100):
        errors.append("空载 GPU 利用率阈值 (idle_gpu_util_pct) 必须在 0 到 100 之间")

    if not _is_finite_number(cfg.idle_power_watts) or float(cfg.idle_power_watts) < 0:
        errors.append("空载功耗阈值 (idle_power_watts) 必须 >= 0")

    alert_min_ok = _is_finite_number(cfg.idle_alert_minutes) and float(cfg.idle_alert_minutes) > 0
    stop_min_ok = _is_finite_number(cfg.idle_stop_minutes) and float(cfg.idle_stop_minutes) > 0
    if not alert_min_ok:
        errors.append("空载告警时长 (idle_alert_minutes) 必须大于 0")
    if not stop_min_ok:
        errors.append("空载自动关机时长 (idle_stop_minutes) 必须大于 0")
    if (
        cfg.enable_idle_guard
        and cfg.idle_auto_stop
        and alert_min_ok
        and stop_min_ok
        and float(cfg.idle_stop_minutes) < float(cfg.idle_alert_minutes)
    ):
        errors.append("启用自动关机时，空载自动关机时长 (idle_stop_minutes) 不能小于空载告警时长 (idle_alert_minutes)")

    if not _is_finite_number(cfg.post_grab_exec_timeout) or float(cfg.post_grab_exec_timeout) < 0:
        errors.append("抢卡后脚本超时 (post_grab_exec_timeout) 必须 >= 0")

    drive_path = cfg.drive_mount_path.strip() if isinstance(cfg.drive_mount_path, str) else ""
    if cfg.post_grab_mount_drive and not drive_path:
        errors.append("启用自动挂载云端硬盘时，挂载路径 (drive_mount_path) 不能为空")

    if cfg.auto_run_mode not in AUTO_RUN_MODE_LABELS:
        errors.append(f"无效自动运行模式 (auto_run_mode): {cfg.auto_run_mode!r}")

    if not _is_finite_number(cfg.auto_run_timeout) or float(cfg.auto_run_timeout) < 0:
        errors.append("自动运行超时 (auto_run_timeout) 必须 >= 0")

    if cfg.auto_run_cell_scope not in AUTO_RUN_CELL_SCOPE_LABELS:
        errors.append(f"无效自动运行单元范围 (auto_run_cell_scope): {cfg.auto_run_cell_scope!r}")

    cells_spec = cfg.auto_run_cells.strip() if isinstance(cfg.auto_run_cells, str) else ""
    if cells_spec:
        try:
            parse_auto_run_cells_spec(cfg.auto_run_cells)
        except ValueError as exc:
            errors.append(f"自动运行单元编号 (auto_run_cells) 无效: {exc}")

    if (
        cfg.auto_run_notebook
        and cfg.auto_run_cell_scope == "selected"
        and not cells_spec
    ):
        errors.append(
            "选择「仅运行指定单元」时，必须填写或选择要自动运行的单元编号（如 1 或 1,2）"
        )

    if not _is_finite_number(cfg.inter_gpu_delay_sec) or float(cfg.inter_gpu_delay_sec) < 0:
        errors.append("型号间随机延迟 (inter_gpu_delay_sec) 必须 >= 0")

    if not _is_finite_number(cfg.max_backoff_sec) or float(cfg.max_backoff_sec) < 0:
        errors.append("最大风控退避时长 (max_backoff_sec) 必须 >= 0")

    if not _is_finite_number(cfg.gpu_cooldown_sec) or float(cfg.gpu_cooldown_sec) < 0:
        errors.append("分型号冷却时长 (gpu_cooldown_sec) 必须 >= 0")

    if not _is_int_value(cfg.max_attempts_per_hour) or cfg.max_attempts_per_hour < 0:
        errors.append("每小时最大尝试次数 (max_attempts_per_hour) 必须为 >= 0 的整数")

    return errors


def to_cli_args(cfg: GrabberConfig) -> list[str]:
    """Convert `cfg` into CLI arguments accepted by `colab_gpu_grabber.py`."""
    cleaned = normalize_config(cfg)
    args: list[str] = [
        "--gpus",
        ",".join(cleaned.selected_accelerators),
        "--interval",
        f"{cleaned.interval:g}",
        "--windows",
        cleaned.windows_spec if cleaned.enable_windows else "0-24",
    ]

    if not cleaned.skip_occupied:
        args.append("--no-skip-occupied")
    if cleaned.high_mem:
        args.append("--high-mem")
    if cleaned.target_count != 1:
        args.extend(["--target-count", str(cleaned.target_count)])
    if cleaned.session_prefix:
        args.extend(["--session-prefix", cleaned.session_prefix])

    if cleaned.assign_retries != 0:
        args.extend(["--assign-retries", str(cleaned.assign_retries)])
    if cleaned.assign_retries > 0 and cleaned.retry_backoff != 10.0:
        args.extend(["--retry-backoff", f"{cleaned.retry_backoff:g}"])
    if cleaned.request_timeout:
        args.extend(["--request-timeout", cleaned.request_timeout])
    if cleaned.subprocess_timeout != 150.0:
        args.extend(["--subprocess-timeout", f"{cleaned.subprocess_timeout:g}"])

    if not cleaned.open_browser:
        args.append("--no-open-browser")
    if cleaned.copy_url:
        args.append("--copy-url")
    if cleaned.notebook_url:
        args.extend(["--notebook-url", cleaned.notebook_url])
    if not cleaned.bind_notebook_session:
        args.append("--no-bind-notebook")
    if cleaned.colab_authuser:
        args.extend(["--authuser", cleaned.colab_authuser])

    if not cleaned.desktop_notify:
        args.append("--no-desktop-notify")
    if not cleaned.sound:
        args.append("--no-sound")
    if cleaned.sound and cleaned.sound_mode != "chime":
        args.extend(["--sound-mode", cleaned.sound_mode])

    if cleaned.enable_webhook and cleaned.webhook_url:
        args.extend(["--webhook", cleaned.webhook_url])
        if cleaned.webhook_provider != "auto":
            args.extend(["--webhook-provider", cleaned.webhook_provider])
        if cleaned.telegram_chat_id:
            args.extend(["--telegram-chat-id", cleaned.telegram_chat_id])

    if cleaned.enable_notify_cmd and cleaned.notify_cmd:
        args.extend(["--notify-cmd", cleaned.notify_cmd])
    if cleaned.notify_title_template and cleaned.notify_title_template != DEFAULT_NOTIFY_TITLE_TEMPLATE:
        args.extend(["--notify-title", cleaned.notify_title_template])

    if cleaned.colab_bin and cleaned.colab_bin != "colab":
        args.extend(["--colab-bin", cleaned.colab_bin])
    if cleaned.auth_mode:
        args.extend(["--auth", cleaned.auth_mode])
    if cleaned.config_path:
        args.extend(["--config", cleaned.config_path])

    if cleaned.reuse_existing:
        args.append("--reuse-existing")
    if cleaned.reconcile_on_retryable_error:
        args.append("--reconcile-retryable")
        if cleaned.reconcile_delay_sec != 3.0:
            args.extend(["--reconcile-delay", f"{cleaned.reconcile_delay_sec:g}"])
    if cleaned.poll_jitter_sec > 0:
        args.extend(["--jitter", f"{cleaned.poll_jitter_sec:g}"])
    if cleaned.allow_cpu_fallback:
        args.append("--allow-cpu-fallback")

    if cleaned.voice_notify:
        args.append("--voice-notify")
        if cleaned.voice_text_template and cleaned.voice_text_template != DEFAULT_VOICE_TEXT_TEMPLATE:
            args.extend(["--voice-text", cleaned.voice_text_template])

    if cleaned.warn_high_burn_rate:
        args.append("--warn-high-burn-rate")
        if cleaned.low_ccu_warn_threshold != 10.0:
            args.extend(["--low-ccu-warn", f"{cleaned.low_ccu_warn_threshold:g}"])

    if cleaned.post_grab_mount_drive:
        args.append("--mount-drive")
        if cleaned.drive_mount_path and cleaned.drive_mount_path != DEFAULT_DRIVE_MOUNT_PATH:
            args.extend(["--drive-mount-path", cleaned.drive_mount_path])
    if cleaned.post_grab_install_packages:
        args.extend(["--post-install", cleaned.post_grab_install_packages])
    if cleaned.post_grab_exec_script:
        args.extend(["--post-exec", cleaned.post_grab_exec_script])
        if cleaned.post_grab_exec_timeout != 300.0:
            args.extend(["--post-exec-timeout", f"{cleaned.post_grab_exec_timeout:g}"])

    if not cleaned.anti_flag_guard:
        args.append("--no-anti-flag")
    if cleaned.inter_gpu_delay_sec != 2.5:
        args.extend(["--inter-gpu-delay", f"{cleaned.inter_gpu_delay_sec:g}"])
    if not cleaned.adaptive_backoff:
        args.append("--no-adaptive-backoff")
    if cleaned.max_backoff_sec != 300.0:
        args.extend(["--max-backoff", f"{cleaned.max_backoff_sec:g}"])
    if cleaned.gpu_cooldown_sec != 300.0:
        args.extend(["--gpu-cooldown", f"{cleaned.gpu_cooldown_sec:g}"])
    if cleaned.max_attempts_per_hour != 60:
        args.extend(["--max-attempts-per-hour", str(cleaned.max_attempts_per_hour)])

    if cleaned.auto_run_notebook:
        args.append("--auto-run-notebook")
    if cleaned.auto_run_mode != "kernel":
        args.extend(["--auto-run-mode", cleaned.auto_run_mode])
    if cleaned.auto_run_notebook_path:
        args.extend(["--auto-run-file", cleaned.auto_run_notebook_path])
    if cleaned.auto_run_timeout != 300.0:
        args.extend(["--auto-run-timeout", f"{cleaned.auto_run_timeout:g}"])
    if cleaned.auto_run_cell_scope == "selected" and cleaned.auto_run_cells:
        args.extend(["--auto-run-cells", cleaned.auto_run_cells])
    if cleaned.auto_regrab_on_disconnect:
        args.append("--auto-regrab")
    if cleaned.auto_run_continue_on_error:
        args.append("--auto-run-continue-on-error")

    return args


def _redact_webhook_url(url: str) -> str:
    """Redact secret token/query components from a webhook URL for display/clipboard."""
    raw = url.strip() if isinstance(url, str) else ""
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "<REDACTED>"
    if not parts.scheme or not parts.netloc:
        return "<REDACTED>"

    host = parts.hostname or ""
    if not host:
        return f"{parts.scheme}://<REDACTED>"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    host_port = f"{host}:{port}" if port is not None else host
    return f"{parts.scheme}://{host_port}/<REDACTED>"


def format_cli_preview(cfg: GrabberConfig, *, redact_secrets: bool = True) -> str:
    """Format a runnable Windows CLI preview string using `start.cmd`."""
    args = to_cli_args(cfg)
    if redact_secrets:
        redacted_args: list[str] = []
        idx = 0
        while idx < len(args):
            arg = args[idx]
            if arg == "--webhook" and idx + 1 < len(args):
                redacted_args.extend([arg, _redact_webhook_url(args[idx + 1])])
                idx += 2
            elif arg.startswith("--webhook="):
                _, raw_val = arg.split("=", 1)
                redacted_args.append(f"--webhook={_redact_webhook_url(raw_val)}")
                idx += 1
            else:
                redacted_args.append(arg)
                idx += 1
        args = redacted_args
    return ".\\start.cmd " + subprocess.list2cmdline(args)
