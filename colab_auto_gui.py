#!/usr/bin/env python3
"""High-DPI Tkinter desktop console for colab-auto GPU/TPU grabber."""

from __future__ import annotations

from collections import deque
import ctypes
from dataclasses import replace
from datetime import datetime
import inspect
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any, Callable, Mapping
import webbrowser

_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

import colab_auto_config as cfg_mod
import colab_auto_ops as ops
import colab_gpu_grabber as grabber
import colab_notebook_runner as nb_runner
import colab_session_binder as binder
import colab_ssh_helper as ssh_helper

UI_FONT_FAMILY = "Microsoft YaHei UI"
MONO_FONT_FAMILY = "Consolas"

MAX_QUEUED_EVENTS = 4096
EVENT_POLL_BATCH_LIMIT = 200
MAX_LOG_BUFFER_ENTRIES = 20000
LOG_FILTER_OPTIONS: tuple[str, ...] = ("全部", "仅告警与错误", "仅成功")

_LOG_TUNNEL_URL_RE = re.compile(
    r"https?://[A-Za-z0-9-]+(?:\.trycloudflare\.com|\.ngrok-free\.app|\.ngrok\.io|\.gradio\.live)(?:/[^\s'\"<>)\]]*)?",
    re.IGNORECASE,
)
_LOG_DRIVE_URL_ID_RE = re.compile(
    r"(https?://(?:colab\.research\.google\.com|colab\.sandbox\.google\.com|drive\.google\.com)/(?:drive/|file/d/))[A-Za-z0-9_-]{8,}",
    re.IGNORECASE,
)
_LOG_WEBHOOK_PATH_RE = re.compile(
    r"(https?://(?:open\.feishu\.cn/open-apis/bot/v2/hook/|open\.larksuite\.com/open-apis/bot/v2/hook/|discord\.com/api/webhooks/\d+/|discordapp\.com/api/webhooks/\d+/|api\.telegram\.org/bot))[^\s/?#'\"<>)\]]+",
    re.IGNORECASE,
)
_LOG_QUERY_SECRET_RE = re.compile(
    r"((?:\b(?:access_token|refresh_token|proxy_token|api_key|token|secret|key)\s*[:=]\s*|Bearer\s+))(?:[\"'][^\s\"'&<>)\]]+[\"']|[^\s&'\"<>)\]]+)",
    re.IGNORECASE,
)
_LOG_LOCAL_USER_DIR_RE = re.compile(
    r"((?:[A-Za-z]:[/\\]Users[/\\]|/(?:Users|home)/))[^/\\\s'\"<>)\]]+",
    re.IGNORECASE,
)


def _sanitize_exported_log_text(text: str) -> str:
    """Redact temporary tunnel URLs, Drive IDs, tokens, and local user paths before exporting logs."""
    if not text:
        return ""
    cleaned = _LOG_TUNNEL_URL_RE.sub("https://<REDACTED_TUNNEL>", text)
    cleaned = _LOG_DRIVE_URL_ID_RE.sub(r"\1<REDACTED_DRIVE_ID>", cleaned)
    cleaned = _LOG_WEBHOOK_PATH_RE.sub(r"\1<REDACTED>", cleaned)
    cleaned = _LOG_QUERY_SECRET_RE.sub(r"\1<REDACTED>", cleaned)
    cleaned = _LOG_LOCAL_USER_DIR_RE.sub(r"\1<USER>", cleaned)
    return cleaned

THEMES: dict[str, dict[str, Any]] = {
    "light": {
        "bg": "#F4F6F9",
        "surface": "#FFFFFF",
        "surface_alt": "#EEF2F6",
        "border": "#D0D7DE",
        "fg": "#1F2328",
        "fg_muted": "#59636E",
        "input_bg": "#FFFFFF",
        "input_fg": "#1F2328",
        "input_disabled_bg": "#F0F2F5",
        "accent": "#2563EB",
        "accent_hover": "#1D4ED8",
        "accent_pressed": "#1E40AF",
        "accent_fg": "#FFFFFF",
        "danger": "#DC2626",
        "danger_hover": "#B91C1C",
        "danger_pressed": "#991B1B",
        "danger_fg": "#FFFFFF",
        "secondary_bg": "#E5EAF0",
        "secondary_hover": "#D5DDE7",
        "select_bg": "#DBEAFE",
        "select_fg": "#1E3A8A",
        "tree_heading_bg": "#EDF1F7",
        "tree_row_even": "#FFFFFF",
        "tree_row_odd": "#F8FAFC",
        "log_bg": "#FFFFFF",
        "log_fg": "#1F2328",
        "log_info": "#1F2328",
        "log_warn": "#B45309",
        "log_error": "#DC2626",
        "log_success": "#15803D",
        "log_time": "#64748B",
        "log_dry": "#7C3AED",
        "status_pills": {
            "idle": ("#E2E8F0", "#334155"),
            "checking": ("#DBEAFE", "#1D4ED8"),
            "running": ("#DBEAFE", "#1E40AF"),
            "waiting_window": ("#FEF3C7", "#92400E"),
            "sleeping": ("#E0F2FE", "#0369A1"),
            "requesting": ("#EDE9FE", "#6D28D9"),
            "grabbed_partial": ("#DCFCE7", "#15803D"),
            "success": ("#DCFCE7", "#166534"),
            "stopped": ("#F1F5F9", "#475569"),
            "error": ("#FEE2E2", "#B91C1C"),
        },
    },
    "dark": {
        "bg": "#0F172A",
        "surface": "#1E293B",
        "surface_alt": "#162032",
        "border": "#334155",
        "fg": "#E2E8F0",
        "fg_muted": "#94A3B8",
        "input_bg": "#0F172A",
        "input_fg": "#F1F5F9",
        "input_disabled_bg": "#1E293B",
        "accent": "#3B82F6",
        "accent_hover": "#2563EB",
        "accent_pressed": "#1D4ED8",
        "accent_fg": "#FFFFFF",
        "danger": "#EF4444",
        "danger_hover": "#DC2626",
        "danger_pressed": "#B91C1C",
        "danger_fg": "#FFFFFF",
        "secondary_bg": "#334155",
        "secondary_hover": "#475569",
        "select_bg": "#1E3A8A",
        "select_fg": "#F8FAFC",
        "tree_heading_bg": "#263349",
        "tree_row_even": "#1E293B",
        "tree_row_odd": "#172133",
        "log_bg": "#0B1220",
        "log_fg": "#E2E8F0",
        "log_info": "#E2E8F0",
        "log_warn": "#FBBF24",
        "log_error": "#F87171",
        "log_success": "#4ADE80",
        "log_time": "#64748B",
        "log_dry": "#C084FC",
        "status_pills": {
            "idle": ("#334155", "#CBD5E1"),
            "checking": ("#1E3A8A", "#93C5FD"),
            "running": ("#1E3A8A", "#93C5FD"),
            "waiting_window": ("#78350F", "#FDE68A"),
            "sleeping": ("#0C4A6E", "#7DD3FC"),
            "requesting": ("#4C1D95", "#DDD6FE"),
            "grabbed_partial": ("#14532D", "#86EFAC"),
            "success": ("#14532D", "#86EFAC"),
            "stopped": ("#334155", "#CBD5E1"),
            "error": ("#7F1D1D", "#FCA5A5"),
        },
    },
}

STATUS_LABELS: dict[str, str] = {
    "idle": "空闲",
    "checking": "检查会话",
    "running": "运行中",
    "waiting_window": "休眠等待",
    "sleeping": "休眠等待",
    "requesting": "申请中",
    "grabbed_partial": "运行中",
    "success": "已抢到",
    "stopped": "已停止",
    "error": "错误",
}

WEBHOOK_HINTS: dict[str, str] = {
    "auto": "提示：自动识别飞书 / 钉钉 / 企业微信 / Discord / ntfy / Bark / Telegram 链接",
    "feishu": "格式：https://open.feishu.cn/open-apis/bot/v2/hook/<token>",
    "dingtalk": "格式：https://oapi.dingtalk.com/robot/send?access_token=<token>",
    "wecom": "格式：https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=<key>",
    "discord": "格式：https://discord.com/api/webhooks/<id>/<token>",
    "ntfy": "格式：https://ntfy.sh/<topic>（支持点击直达 Colab 链接）",
    "bark": "格式：https://api.day.app/<device_key>",
    "telegram": "格式：https://api.telegram.org/bot<token>/sendMessage（须填写下方 Chat ID）",
    "generic": "格式：任意 HTTP(S) 接口，POST JSON {title, body, message, text}",
}

AUTH_OPTIONS: tuple[tuple[str, str], ...] = (
    ("默认(空)", ""),
    ("oauth2", "oauth2"),
    ("adc", "adc"),
)
AUTH_LABEL_TO_VALUE = dict(AUTH_OPTIONS)
AUTH_VALUE_TO_LABEL = {value: label for label, value in AUTH_OPTIONS}

_ACCEL_SHORT_DESC: dict[str, str] = {
    "L4": "22.5GB",
    "A100": "40/80GB",
    "G4": "新一代",
    "T4": "基础",
    "H100": "80GB 旗舰",
    "V5E1": "v5e-1",
    "V6E1": "v6e-1",
}


def _accel_kind(name: str) -> str:
    return "TPU" if name in cfg_mod.TPU_ACCELERATORS else "GPU"


def _format_bjt_clock(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=grabber.BJT)
    return dt.astimezone(grabber.BJT).strftime("%Y-%m-%d %H:%M:%S")


def _parse_int_or_invalid(raw: str, invalid_value: int) -> int:
    text = raw.strip()
    if not text:
        return invalid_value
    try:
        return int(text)
    except ValueError:
        return invalid_value


def _parse_float_or_invalid(raw: str, invalid_value: float) -> float:
    text = raw.strip()
    if not text:
        return invalid_value
    try:
        return float(text)
    except ValueError:
        return invalid_value


def _format_active_profile_label(profile_name: str) -> str:
    clean = profile_name.strip() if isinstance(profile_name, str) else ""
    return f"配置: {clean}" if clean else "配置: 默认"


def _parse_raw_param_input(raw_text: object) -> Any:
    """Parse a Colab `{type: "raw"}` / numeric input string into a typed Python value."""
    raw_s = str(raw_text).strip()
    if raw_s == "None":
        return None
    if raw_s == "True":
        return True
    if raw_s == "False":
        return False
    try:
        return int(raw_s)
    except ValueError:
        pass
    try:
        val = float(raw_s)
        if val == val and val not in (float("inf"), float("-inf")):
            return val
    except ValueError:
        pass
    return raw_s


def _safe_float(val: object, default: float = 0.0) -> float:
    """Safely coerce a numeric metric value to finite float."""
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if num != num or num in (float("inf"), float("-inf")):
        return default
    return num


def _safe_int(val: object, default: int = 0) -> int:
    """Safely coerce a numeric metric value to int."""
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(float(val))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _parse_interval_seconds(raw: object, default: float = 5.0) -> float:
    """Parse an interval input like `'5s'` or `5` into clamped seconds `[1.0, 300.0]`."""
    text = str(raw or "").strip().lower()
    if text.endswith("s"):
        text = text[:-1].strip()
    val = _safe_float(text, default)
    if val <= 0:
        return default
    return max(1.0, min(300.0, val))


def _format_interval_label(sec: float) -> str:
    """Format interval seconds cleanly for the monitor combobox."""
    if abs(sec - round(sec)) < 1e-6:
        return f"{int(round(sec))}s"
    return f"{sec:g}s"


def _vram_bar_color(pct: float) -> str:
    """Return status fill color for GPU VRAM utilization percentage."""
    if pct < 75.0:
        return "#10b981"
    if pct <= 90.0:
        return "#f59e0b"
    return "#ef4444"


def _format_perf_config_summary(metrics: Mapping[str, Any], session_name: str) -> str:
    """Build the hero card configuration or runtime summary line from performance metrics."""
    prof = metrics.get("profile") if isinstance(metrics.get("profile"), Mapping) else {}
    gpu = metrics.get("gpu") if isinstance(metrics.get("gpu"), Mapping) else {}
    has_profile = any(
        prof.get(k) not in (None, "")
        for k in (
            "preset_id",
            "override_mode",
            "a100_profile",
            "drafting",
            "kv",
            "prefill_chunk",
            "ple_io",
            "reasoning_effort",
            "temperature",
        )
    )
    if has_profile:
        preset = str(prof.get("preset_id") or "").strip()
        ov_mode = str(prof.get("override_mode") or "").strip()
        if preset and ov_mode:
            head = f"{preset} ({ov_mode})"
        else:
            head = preset or ov_mode or "自定义配置"
        parts: list[str] = [head]
        a100 = str(prof.get("a100_profile") or "").strip()
        if a100:
            parts.append(f"A100={a100}")
        drafting = str(prof.get("drafting") or "").strip()
        if drafting:
            parts.append(f"drafting={drafting}")
        kv_val = str(prof.get("kv") or "").strip()
        if kv_val:
            kv_hbm = prof.get("kv_full_hbm")
            kv_suffix = "(HBM)" if kv_hbm else ""
            parts.append(f"kv={kv_val}{kv_suffix}")
        pf_chunk = prof.get("prefill_chunk")
        if pf_chunk not in (None, ""):
            parts.append(f"PF={pf_chunk}")
        ple_io = str(prof.get("ple_io") or "").strip()
        if ple_io:
            parts.append(f"PLE={ple_io}")
        effort = str(prof.get("reasoning_effort") or "").strip()
        if effort:
            parts.append(f"effort={effort}")
        temp = prof.get("temperature")
        if temp not in (None, ""):
            parts.append(f"T={temp}")
        return " · ".join(parts)

    k_state = str(metrics.get("kernel_state") or "UNKNOWN").strip()
    gpu_name = str(gpu.get("name") or "N/A").strip()
    return f"会话: {session_name} · 内核: {k_state} · GPU: {gpu_name}"


def _widget_within(widget: Any, ancestor: tk.Misc) -> bool:
    cur = widget
    while cur is not None:
        if cur is ancestor:
            return True
        cur = getattr(cur, "master", None)
    return False


def _bind_dialog_canvas_mousewheel(
    win: tk.Toplevel,
    canvas: tk.Canvas,
    *,
    scope_widget: tk.Widget | None = None,
) -> None:
    """Bind dialog-scoped wheel scrolling without clobbering main-window `bind_all` handlers."""

    def _on_wheel(event: Any) -> None:
        widget = getattr(event, "widget", None)
        if isinstance(widget, (tk.Listbox, tk.Text)):
            return
        if scope_widget is not None and not _widget_within(widget, scope_widget):
            return
        try:
            bbox = canvas.bbox("all")
            if not bbox or bbox[3] - bbox[1] <= canvas.winfo_height():
                return
            raw_delta = getattr(event, "delta", 0)
            delta = int(-1 * (raw_delta / 120)) if raw_delta else 0
            if delta == 0 and raw_delta:
                delta = -1 if raw_delta > 0 else 1
            if delta:
                canvas.yview_scroll(delta, "units")
        except tk.TclError:
            pass

    win.bind("<MouseWheel>", _on_wheel, add="+")


class _BoundedEventQueue:
    """Thread-safe bounded FIFO event queue preserving order during overflow eviction."""

    _DROPPABLE_PRIMARY: tuple[str, ...] = ("log",)
    _DROPPABLE_SECONDARY: tuple[str, ...] = (
        "status",
        "keep_alive_status",
        "idle_guard_status",
    )

    def __init__(self, maxlen: int = MAX_QUEUED_EVENTS) -> None:
        self._maxlen = max(1, int(maxlen))
        self._items: deque[tuple[str, Any]] = deque()
        self._lock = threading.Lock()

    def _evict_oldest_matching(self, kinds: tuple[str, ...]) -> bool:
        for idx, item in enumerate(self._items):
            kind = item[0] if isinstance(item, tuple) and item else None
            if kind in kinds:
                del self._items[idx]
                return True
        return False

    def put(
        self,
        item: tuple[str, Any],
        block: bool = True,
        timeout: float | None = None,
    ) -> None:
        del block, timeout
        with self._lock:
            if len(self._items) >= self._maxlen:
                evicted = self._evict_oldest_matching(self._DROPPABLE_PRIMARY)
                if not evicted:
                    evicted = self._evict_oldest_matching(self._DROPPABLE_SECONDARY)
                if not evicted:
                    kind = item[0] if isinstance(item, tuple) and item else None
                    if kind in (self._DROPPABLE_PRIMARY + self._DROPPABLE_SECONDARY):
                        return
                    for idx, existing in enumerate(self._items):
                        ex_kind = (
                            existing[0]
                            if isinstance(existing, tuple) and existing
                            else None
                        )
                        if ex_kind != "clipboard_copy":
                            del self._items[idx]
                            break
                    else:
                        self._items.popleft()
            self._items.append(item)

    def get_nowait(self) -> tuple[str, Any]:
        with self._lock:
            if not self._items:
                raise queue.Empty
            return self._items.popleft()

    def empty(self) -> bool:
        with self._lock:
            return not self._items

    def qsize(self) -> int:
        with self._lock:
            return len(self._items)


def _format_telemetry_brief(sample: ops.TelemetrySample) -> str:
    util_s = f"{sample.gpu_util_pct:.0f}%" if sample.gpu_util_pct is not None else "N/A"
    power_s = f"{sample.power_watts:.1f}W" if sample.power_watts is not None else "N/A"
    parts = [sample.gpu_name, util_s, power_s]
    if sample.temp_c is not None:
        parts.append(f"{sample.temp_c:.0f}°C")
    return " ".join(parts)


_SESSION_TRACK_LIMIT = 32


def _format_elapsed_duration(elapsed_sec: float) -> str:
    total_sec = max(0, int(elapsed_sec))
    if total_sec < 60:
        return f"{total_sec}s"
    minutes = total_sec // 60
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    rem_min = minutes % 60
    return f"{hours}h {rem_min}m" if rem_min else f"{hours}h"


def _parent_remote_path(raw_path: str) -> str:
    clean = raw_path.strip()
    if not clean or clean == "/":
        return "/"
    had_leading_slash = clean.startswith("/")
    trimmed = clean.rstrip("/")
    if not trimmed:
        return "/"
    if "/" not in trimmed.lstrip("/"):
        return "/"
    parent = trimmed.rsplit("/", 1)[0]
    if not parent:
        return "/"
    return parent if had_leading_slash or parent.startswith("/") else parent


def _join_remote_path(base_dir: str, name: str) -> str:
    clean_name = name.strip().strip("/")
    clean_base = base_dir.strip()
    if not clean_name:
        return clean_base or "/content"
    if not clean_base or clean_base == "/":
        return f"/{clean_name}"
    return f"{clean_base.rstrip('/')}/{clean_name}"


def _log_matches_filter(tag: str, filter_label: str) -> bool:
    if filter_label == "仅告警与错误":
        return tag in ("WARN", "ERROR")
    if filter_label == "仅成功":
        return tag == "SUCCESS"
    return True


def _format_guard_status_text(guard_status: Mapping[str, Any]) -> str:
    enabled = bool(guard_status.get("enabled", True))
    attempts = int(guard_status.get("attempts_last_hour", 0) or 0)
    max_attempts = int(guard_status.get("max_attempts_per_hour", 0) or 0)
    if not enabled:
        return "防风控: 未开启（标准快速）"

    budget = f"近1小时 {attempts}/{max_attempts} 次" if max_attempts > 0 else f"近1小时 {attempts} 次"
    extras: list[str] = []
    cooldowns = guard_status.get("cooldowns")
    if isinstance(cooldowns, Mapping) and cooldowns:
        cd_parts = [
            f"{k} {float(v):.0f}s"
            for k, v in cooldowns.items()
            if isinstance(v, (int, float)) and float(v) > 0
        ]
        if cd_parts:
            extras.append("冷却: " + ", ".join(cd_parts[:3]))
    backoff = float(guard_status.get("backoff_remaining_sec", 0.0) or 0.0)
    streak = int(guard_status.get("consecutive_failed_rounds", 0) or 0)
    if backoff > 0.5:
        extras.append(f"退避 {backoff:.0f}s")
    elif streak > 0:
        extras.append(f"连败 {streak} 轮")
    return "防风控: 已启用 | " + budget + (" | " + " | ".join(extras) if extras else "")


class _ScrollableTab(ttk.Frame):
    """Vertically scrollable container for Notebook tab pages."""

    def __init__(self, master: tk.Misc) -> None:
        super().__init__(master, style="Surface.TFrame")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        self.canvas = tk.Canvas(self, highlightthickness=0, bd=0)
        self.scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.content = ttk.Frame(self.canvas, style="Surface.TFrame", padding=(12, 10))
        self._window_id = self.canvas.create_window((0, 0), window=self.content, anchor="nw")

        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.scrollbar.grid(row=0, column=1, sticky="ns")

        self.content.bind("<Configure>", self._on_content_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.canvas.bind("<Enter>", self._bind_wheel)
        self.canvas.bind("<Leave>", self._unbind_wheel)
        self.content.bind("<Enter>", self._bind_wheel)
        self.content.bind("<Leave>", self._unbind_wheel)

    def _on_content_configure(self, _event: tk.Event[Any] | None = None) -> None:
        try:
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        except tk.TclError:
            pass

    def _on_canvas_configure(self, event: tk.Event[Any]) -> None:
        try:
            self.canvas.itemconfigure(self._window_id, width=event.width)
        except tk.TclError:
            pass

    def _bind_wheel(self, _event: tk.Event[Any] | None = None) -> None:
        try:
            self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)
        except tk.TclError:
            pass

    def _unbind_wheel(self, _event: tk.Event[Any] | None = None) -> None:
        try:
            self.canvas.unbind_all("<MouseWheel>")
        except tk.TclError:
            pass

    def _on_mousewheel(self, event: tk.Event[Any]) -> None:
        widget = getattr(event, "widget", None)
        if isinstance(widget, (tk.Listbox, tk.Text)):
            return
        try:
            bbox = self.canvas.bbox("all")
            if not bbox:
                return
            if bbox[3] - bbox[1] <= self.canvas.winfo_height():
                return
            delta = int(-1 * (event.delta / 120)) if event.delta else 0
            if delta == 0 and event.delta:
                delta = -1 if event.delta > 0 else 1
            if delta:
                self.canvas.yview_scroll(delta, "units")
        except tk.TclError:
            pass

    def apply_theme(self, bg_color: str) -> None:
        self.canvas.configure(bg=bg_color)


class ColabAutoApp:
    """Main desktop GUI controller for colab-auto."""

    def __init__(
        self,
        root: tk.Tk,
        *,
        config_path: Path | str = cfg_mod.DEFAULT_CONFIG_PATH,
        profiles_dir: Path | str | None = None,
        auto_refresh: bool | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        browser_opener: Callable[..., bool] = webbrowser.open,
        clock: Callable[[], datetime] = grabber.now_bjt,
        show_popups: bool = True,
        unassign_fn: Callable[[str, grabber.GlobalCliOptions | None], tuple[bool, str]] | None = None,
    ) -> None:
        self.root = root
        self.config_path = Path(config_path)
        if profiles_dir is not None:
            self.profiles_dir = Path(profiles_dir)
        elif self.config_path.resolve() != cfg_mod.DEFAULT_CONFIG_PATH.resolve():
            self.profiles_dir = self.config_path.parent / "profiles"
        else:
            self.profiles_dir = cfg_mod.DEFAULT_PROFILES_DIR
        self._runner = runner
        self._browser_opener = browser_opener
        self._clock = clock
        self.show_popups = bool(show_popups)
        self._unassign_fn = unassign_fn

        self.config = cfg_mod.load_config(self.config_path)
        self.current_theme = (
            self.config.theme if self.config.theme in THEMES else "light"
        )
        self.available_order: list[str] = list(self.config.available_order)
        self._saved_notebooks: list[str] = list(self.config.saved_notebooks)

        self._event_queue = _BoundedEventQueue(maxlen=MAX_QUEUED_EVENTS)
        self._after_ids: set[str] = set()
        self._clock_after_id: str | None = None
        self._poll_after_id: str | None = None
        self._preview_after_id: str | None = None
        self._auto_regrab_after_id: str | None = None
        self._closing = False
        self._suppress_ui_traces = False

        self._inflight_lock = threading.Lock()
        self._inflight_tasks: set[str] = set()
        self._open_dialogs: list[tk.Toplevel] = []
        self._dialog_theme_updaters: dict[int, Callable[[dict[str, Any]], None]] = {}
        self._file_dialogs: dict[int, dict[str, Any]] = {}
        self._next_file_dialog_id = 0
        self._var_traces: list[tuple[tk.Variable, str]] = []
        self._op_stop_event = threading.Event()
        self._log_entries: deque[tuple[str, str]] = deque(maxlen=MAX_LOG_BUFFER_ENTRIES)
        self._session_started_at: dict[str, datetime] = {}
        self._session_hardware: dict[str, str] = {}

        self._grab_thread: threading.Thread | None = None
        self._stop_event: threading.Event | None = None
        self._keep_alive_thread: threading.Thread | None = None
        self._keep_alive_stop_event: threading.Event | None = None
        self._keep_alive_session: str | None = None
        self._idle_guard_thread: threading.Thread | None = None
        self._idle_guard_stop_event: threading.Event | None = None
        self._idle_guard_session: str | None = None
        self._keep_alive_status_text = "保活未开启"
        self._idle_guard_status_text = "防空烧未开启"
        self._last_telemetry_text = ""

        self._is_grabbing = False
        self._current_state = "idle"
        self._round_num = 0
        self._grabbed_count = 0
        self._target_count = self.config.target_count
        self._sessions: list[grabber.SessionInfo] = []
        self._bindings_path: Path | None = None
        self._log_line_count = 0

        self._scrollable_tabs: list[_ScrollableTab] = []
        self._divider_frames: list[tk.Frame] = []

        self.style = ttk.Style(self.root)
        self._configure_window()
        self._init_variables()
        self._build_ui()
        self.apply_config_to_ui(self.config)
        self.refresh_profiles_list()
        self._bind_traces()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._schedule_clock_tick()
        self._schedule_event_poll()

        self.append_log(
            "INFO",
            f"[{_format_bjt_clock(self._clock())} BJT] Colab Auto 控制台已就绪。",
        )
        self.log_startup_prerequisites()

        should_refresh = (
            self.config.auto_refresh_sessions
            if auto_refresh is None
            else bool(auto_refresh)
        )
        if should_refresh:
            self.refresh_sessions()

    def _configure_window(self) -> None:
        self.root.title("Colab Auto · 智能抢卡与会话控制台")
        self.root.geometry("1140x780")
        self.root.minsize(940, 650)
        self._disable_input_wheel_mutation()

    def _disable_input_wheel_mutation(self) -> None:
        """Prevent closed Combobox/Spinbox wheel scrolling inside scrollable tabs."""
        for cls in ("TCombobox", "TSpinbox"):
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                try:
                    self.root.unbind_class(cls, seq)
                except tk.TclError:
                    pass

    def _init_variables(self) -> None:
        self.accel_vars: dict[str, tk.BooleanVar] = {
            name: tk.BooleanVar(master=self.root, value=False)
            for name in cfg_mod.ALL_ACCELERATORS
        }
        self.skip_occupied_var = tk.BooleanVar(master=self.root, value=True)
        self.high_mem_var = tk.BooleanVar(master=self.root, value=False)
        self.reuse_existing_var = tk.BooleanVar(master=self.root, value=False)
        self.reconcile_retryable_var = tk.BooleanVar(master=self.root, value=False)
        self.reconcile_delay_var = tk.StringVar(master=self.root, value="3")
        self.allow_cpu_fallback_var = tk.BooleanVar(master=self.root, value=False)
        self.warn_high_burn_rate_var = tk.BooleanVar(master=self.root, value=False)
        self.low_ccu_warn_var = tk.StringVar(master=self.root, value="10")
        self.target_count_var = tk.StringVar(master=self.root, value="1")
        self.session_prefix_var = tk.StringVar(master=self.root, value="")
        self.enable_windows_var = tk.BooleanVar(master=self.root, value=True)
        self.windows_spec_var = tk.StringVar(master=self.root, value="6-11,14-20")
        self.interval_var = tk.StringVar(master=self.root, value="30")
        self.poll_jitter_var = tk.StringVar(master=self.root, value="0")
        self.assign_retries_var = tk.StringVar(master=self.root, value="0")

        self.open_browser_var = tk.BooleanVar(master=self.root, value=True)
        self.copy_url_var = tk.BooleanVar(master=self.root, value=True)
        self.desktop_notify_var = tk.BooleanVar(master=self.root, value=True)
        self.popup_alert_var = tk.BooleanVar(master=self.root, value=True)
        self.sound_var = tk.BooleanVar(master=self.root, value=True)
        self.sound_mode_label_var = tk.StringVar(
            master=self.root, value=cfg_mod.SOUND_MODE_LABELS["chime"]
        )
        self.voice_notify_var = tk.BooleanVar(master=self.root, value=False)
        self.voice_text_template_var = tk.StringVar(
            master=self.root, value=cfg_mod.DEFAULT_VOICE_TEXT_TEMPLATE
        )
        self.enable_webhook_var = tk.BooleanVar(master=self.root, value=False)
        self.webhook_provider_label_var = tk.StringVar(
            master=self.root, value=cfg_mod.WEBHOOK_PROVIDER_LABELS["auto"]
        )
        self.webhook_url_var = tk.StringVar(master=self.root, value="")
        self.webhook_hint_var = tk.StringVar(
            master=self.root, value=WEBHOOK_HINTS["auto"]
        )
        self.telegram_chat_id_var = tk.StringVar(master=self.root, value="")
        self.enable_notify_cmd_var = tk.BooleanVar(master=self.root, value=False)
        self.notify_cmd_var = tk.StringVar(master=self.root, value="")
        self.notify_title_template_var = tk.StringVar(
            master=self.root, value=cfg_mod.DEFAULT_NOTIFY_TITLE_TEMPLATE
        )

        self.notebook_url_var = tk.StringVar(master=self.root, value="")
        self.bind_notebook_session_var = tk.BooleanVar(master=self.root, value=True)
        self.colab_authuser_var = tk.StringVar(master=self.root, value="")
        self.auto_run_notebook_var = tk.BooleanVar(master=self.root, value=False)
        self.auto_run_mode_label_var = tk.StringVar(
            master=self.root, value=cfg_mod.AUTO_RUN_MODE_LABELS["kernel"]
        )
        self.auto_run_cell_scope_var = tk.StringVar(
            master=self.root, value=cfg_mod.AUTO_RUN_CELL_SCOPE_LABELS["all"]
        )
        self.auto_run_cells_var = tk.StringVar(master=self.root, value="")
        self.auto_run_notebook_path_var = tk.StringVar(master=self.root, value="")
        self.auto_run_timeout_var = tk.StringVar(master=self.root, value="300")
        self.auto_run_continue_on_error_var = tk.BooleanVar(
            master=self.root, value=False
        )
        self.auto_run_debug_window_var = tk.BooleanVar(
            master=self.root, value=True
        )
        self._debug_windows: dict[str, dict[str, Any]] = {}
        self._active_autorun_session: str | None = None
        self._nb_state_store_path: Path = nb_runner.default_session_nb_state_path(
            self.config_path.parent
        )
        self._session_nb_states: dict[str, dict[str, Any]] = (
            nb_runner.load_session_nb_states(self._nb_state_store_path)
        )
        self._dirty_nb_state_sessions: set[str] = set()
        self._nb_state_flush_after_id: str | None = None
        self._probed_nb_sessions: set[str] = set()
        self.nb_status_badge_var = tk.StringVar(master=self.root, value="⚪ 未选会话")
        self.nb_status_detail_var = tk.StringVar(
            master=self.root, value="选中活跃会话即可查看笔记运行状态与外部公网 API"
        )
        self.nb_status_api_url: str = ""

        self.anti_flag_guard_var = tk.BooleanVar(master=self.root, value=True)
        self.inter_gpu_delay_var = tk.StringVar(master=self.root, value="2.5")
        self.adaptive_backoff_var = tk.BooleanVar(master=self.root, value=True)
        self.max_backoff_var = tk.StringVar(master=self.root, value="300")
        self.gpu_cooldown_var = tk.StringVar(master=self.root, value="300")
        self.max_attempts_per_hour_var = tk.StringVar(master=self.root, value="60")
        self.rhythm_estimate_var = tk.StringVar(
            master=self.root, value="预计高频阈值: ≤ 60 次/小时"
        )

        self.post_grab_mount_drive_var = tk.BooleanVar(master=self.root, value=False)
        self.drive_mount_path_var = tk.StringVar(
            master=self.root, value=cfg_mod.DEFAULT_DRIVE_MOUNT_PATH
        )
        self.post_grab_install_packages_var = tk.StringVar(master=self.root, value="")
        self.post_grab_exec_script_var = tk.StringVar(master=self.root, value="")
        self.post_grab_exec_timeout_var = tk.StringVar(master=self.root, value="300")
        self.verify_stop_on_server_var = tk.BooleanVar(master=self.root, value=True)
        self.allow_orphan_unassign_var = tk.BooleanVar(master=self.root, value=True)
        self.enable_keep_alive_var = tk.BooleanVar(master=self.root, value=False)
        self.keep_alive_interval_min_var = tk.StringVar(master=self.root, value="15")
        self.auto_regrab_on_disconnect_var = tk.BooleanVar(
            master=self.root, value=False
        )
        self.enable_idle_guard_var = tk.BooleanVar(master=self.root, value=False)
        self.idle_poll_interval_sec_var = tk.StringVar(master=self.root, value="60")
        self.idle_gpu_util_pct_var = tk.StringVar(master=self.root, value="5")
        self.idle_power_watts_var = tk.StringVar(master=self.root, value="0")
        self.idle_alert_minutes_var = tk.StringVar(master=self.root, value="5")
        self.idle_stop_minutes_var = tk.StringVar(master=self.root, value="10")
        self.idle_auto_stop_var = tk.BooleanVar(master=self.root, value=False)

        self.retry_backoff_var = tk.StringVar(master=self.root, value="10")
        self.request_timeout_var = tk.StringVar(master=self.root, value="")
        self.subprocess_timeout_var = tk.StringVar(master=self.root, value="150")
        self.auth_mode_label_var = tk.StringVar(master=self.root, value="默认(空)")
        self.cli_config_path_var = tk.StringVar(master=self.root, value="")
        self.colab_bin_var = tk.StringVar(master=self.root, value="colab")

        self.theme_var = tk.StringVar(master=self.root, value="light")
        self.always_on_top_var = tk.BooleanVar(master=self.root, value=False)
        self.auto_scroll_log_var = tk.BooleanVar(master=self.root, value=True)
        self.auto_refresh_sessions_var = tk.BooleanVar(master=self.root, value=True)
        self.confirm_before_stop_session_var = tk.BooleanVar(
            master=self.root, value=True
        )
        self.log_font_size_var = tk.StringVar(master=self.root, value="10")
        self.max_log_lines_var = tk.StringVar(master=self.root, value="1000")

        self.active_profile_var = tk.StringVar(master=self.root, value="配置: 默认")
        self.selected_profile_var = tk.StringVar(master=self.root, value="")
        self.preset_var = tk.StringVar(master=self.root, value="")
        self.stats_var = tk.StringVar(master=self.root, value="轮次: 0 | 已抢: 0/1")
        self.clock_var = tk.StringVar(
            master=self.root, value=f"北京时间 {_format_bjt_clock(self._clock())}"
        )
        self.order_preview_var = tk.StringVar(master=self.root, value="")
        self.usage_var = tk.StringVar(
            master=self.root, value="账户配额: 点击“查配额”查看"
        )
        self.guard_status_var = tk.StringVar(
            master=self.root, value="防风控: 已启用 | 近1小时 0/60 次"
        )
        self.selected_session_var = tk.StringVar(
            master=self.root, value="请在上方列表点击选择一个活跃会话"
        )
        self.monitor_status_var = tk.StringVar(
            master=self.root, value="监护状态: 保活未开启 | 防空烧未开启"
        )
        self.log_filter_var = tk.StringVar(master=self.root, value="全部")
        self.log_count_var = tk.StringVar(master=self.root, value="0 行")
        self.config_path_var = tk.StringVar(
            master=self.root, value=str(self.config_path)
        )

    def _build_ui(self) -> None:
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(2, weight=1)

        self._build_top_bar()

        top_divider = tk.Frame(self.root, height=1, bd=0, highlightthickness=0)
        top_divider.grid(row=1, column=0, sticky="ew")
        self._divider_frames.append(top_divider)

        self.main_paned = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        self.main_paned.grid(row=2, column=0, sticky="nsew", padx=8, pady=8)

        self.left_pane = ttk.Frame(self.main_paned, style="Card.TFrame", width=460)
        self.right_pane = ttk.Frame(self.main_paned, width=460)

        self.main_paned.add(self.left_pane, weight=1)
        self.main_paned.add(self.right_pane, weight=1)

        self._build_left_panel()
        self._build_right_panel()

    def _build_top_bar(self) -> None:
        topbar = ttk.Frame(self.root, style="Topbar.TFrame", padding=(14, 8))
        topbar.grid(row=0, column=0, sticky="ew")
        topbar.columnconfigure(4, weight=1)

        title_lbl = ttk.Label(
            topbar, text="Colab Auto", style="TopTitle.TLabel"
        )
        title_lbl.grid(row=0, column=0, sticky="w")

        subtitle_lbl = ttk.Label(
            topbar, text="智能抢卡与会话控制台", style="TopbarMuted.TLabel"
        )
        subtitle_lbl.grid(row=0, column=1, sticky="w", padx=(8, 12))

        self.status_pill_label = tk.Label(
            topbar,
            text=STATUS_LABELS["idle"],
            font=(UI_FONT_FAMILY, 9, "bold"),
            padx=10,
            pady=3,
            bd=0,
            relief="flat",
        )
        self.status_pill_label.grid(row=0, column=2, sticky="w", padx=(0, 12))

        stats_lbl = ttk.Label(
            topbar, textvariable=self.stats_var, style="Topbar.TLabel"
        )
        stats_lbl.grid(row=0, column=3, sticky="w", padx=(0, 12))

        clock_lbl = ttk.Label(
            topbar, textvariable=self.clock_var, style="TopbarMuted.TLabel"
        )
        clock_lbl.grid(row=0, column=4, sticky="w")

        profile_lbl = ttk.Label(
            topbar,
            textvariable=self.active_profile_var,
            style="SurfaceAltMuted.TLabel",
            padding=(8, 2),
        )
        profile_lbl.grid(row=0, column=5, sticky="e")

        # Compact second toolbar row so 940x650 never clips controls horizontally
        tools = ttk.Frame(topbar, style="Topbar.TFrame")
        tools.grid(row=1, column=0, columnspan=6, sticky="ew", pady=(6, 0))

        ttk.Label(tools, text="快捷方案:", style="TopbarMuted.TLabel").pack(
            side="left", padx=(0, 6)
        )
        self.preset_combo = ttk.Combobox(
            tools,
            textvariable=self.preset_var,
            values=list(cfg_mod.BUILTIN_PRESETS.keys()),
            state="readonly",
            width=21,
        )
        self.preset_combo.pack(side="left", padx=(0, 8))
        self.preset_combo.bind("<<ComboboxSelected>>", self._on_preset_selected)

        ttk.Button(
            tools,
            text="环境自检",
            style="Topbar.TButton",
            command=self.run_doctor_check,
        ).pack(side="left", padx=(0, 6))

        ttk.Button(
            tools,
            text="硬件规格",
            style="Topbar.TButton",
            command=self.show_hardware_specs,
        ).pack(side="left", padx=(0, 8))

        self.topmost_check = ttk.Checkbutton(
            tools,
            text="置顶",
            variable=self.always_on_top_var,
            style="Topbar.TCheckbutton",
            command=self._apply_always_on_top,
        )
        self.topmost_check.pack(side="right")

        self.theme_toggle_btn = ttk.Button(
            tools,
            text="🌙 深色",
            style="Topbar.TButton",
            command=self._toggle_theme,
            width=9,
        )
        self.theme_toggle_btn.pack(side="right", padx=(0, 8))

    def _build_left_panel(self) -> None:
        self.left_pane.columnconfigure(0, weight=1)
        self.left_pane.rowconfigure(0, weight=1)

        self.notebook = ttk.Notebook(self.left_pane)
        self.notebook.grid(row=0, column=0, sticky="nsew", padx=2, pady=(2, 0))

        self._build_strategy_tab()
        self._build_notify_tab()
        self._build_links_advanced_tab()
        self._build_personalization_tab()

        action_divider = tk.Frame(
            self.left_pane, height=1, bd=0, highlightthickness=0
        )
        action_divider.grid(row=1, column=0, sticky="ew")
        self._divider_frames.append(action_divider)

        self._build_action_bar()

    def _make_tab_page(self, title: str) -> ttk.Frame:
        tab = _ScrollableTab(self.notebook)
        self._scrollable_tabs.append(tab)
        self.notebook.add(tab, text=title)
        tab.content.columnconfigure(0, weight=1)
        return tab.content

    def _build_strategy_tab(self) -> None:
        page = self._make_tab_page("抢卡与目标")

        # 1. Accelerator selection & priority order
        accel_card = ttk.LabelFrame(
            page, text="① 加速器勾选与优先级排序", padding=(10, 8)
        )
        accel_card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        accel_card.columnconfigure(0, weight=1)
        accel_card.columnconfigure(1, weight=1)

        checks_frame = ttk.Frame(accel_card, style="Surface.TFrame")
        checks_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 10))

        for idx, name in enumerate(cfg_mod.ALL_ACCELERATORS):
            kind = _accel_kind(name)
            desc = _ACCEL_SHORT_DESC.get(name, "")
            label = f"{name} [{kind}]" + (f" · {desc}" if desc else "")
            cb = ttk.Checkbutton(
                checks_frame,
                text=label,
                variable=self.accel_vars[name],
                style="Surface.TCheckbutton",
                command=lambda n=name: self._on_accel_checkbox_changed(n),
            )
            cb.grid(row=idx, column=0, sticky="w", pady=2)

        order_frame = ttk.Frame(accel_card, style="Surface.TFrame")
        order_frame.grid(row=0, column=1, sticky="nsew")
        order_frame.columnconfigure(0, weight=1)
        order_frame.rowconfigure(1, weight=1)

        ttk.Label(
            order_frame, text="申请优先级（从上到下）:", style="Muted.TLabel"
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))

        self.priority_listbox = tk.Listbox(
            order_frame,
            height=7,
            width=15,
            exportselection=False,
            font=(UI_FONT_FAMILY, 9),
            relief="solid",
            bd=1,
            highlightthickness=0,
        )
        self.priority_listbox.grid(row=1, column=0, sticky="nsew")
        self.priority_listbox.bind(
            "<Double-Button-1>", self._on_priority_double_click
        )

        btn_col = ttk.Frame(order_frame, style="Surface.TFrame")
        btn_col.grid(row=1, column=1, sticky="ns", padx=(6, 0))

        ttk.Button(
            btn_col,
            text="↑ 上移",
            style="Small.TButton",
            command=self.move_accelerator_up,
            width=10,
        ).pack(fill="x", pady=(0, 5))
        ttk.Button(
            btn_col,
            text="↓ 下移",
            style="Small.TButton",
            command=self.move_accelerator_down,
            width=10,
        ).pack(fill="x", pady=(0, 5))
        ttk.Button(
            btn_col,
            text="恢复默认顺序",
            style="Small.TButton",
            command=self.reset_accelerator_order,
            width=10,
        ).pack(fill="x")

        ttk.Label(
            accel_card,
            textvariable=self.order_preview_var,
            style="Surface.TLabel",
            wraplength=385,
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))

        # 2. Target notebook & auto-run
        nb_card = ttk.LabelFrame(
            page, text="② 目标笔记本与自动运行", padding=(10, 8)
        )
        nb_card.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        nb_card.columnconfigure(0, weight=1)

        ttk.Label(
            nb_card,
            text="目标笔记本直连 URL (--notebook-url):",
            style="Surface.TLabel",
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))

        nb_url_row = ttk.Frame(nb_card, style="Surface.TFrame")
        nb_url_row.grid(row=1, column=0, columnspan=3, sticky="ew")
        nb_url_row.columnconfigure(0, weight=1)

        self.notebook_combo = ttk.Combobox(
            nb_url_row,
            textvariable=self.notebook_url_var,
            values=self._saved_notebooks,
        )
        self.notebook_combo.grid(row=0, column=0, sticky="ew", padx=(0, 4))

        ttk.Button(
            nb_url_row,
            text="加入常用",
            style="Small.TButton",
            command=self.add_current_notebook,
            width=8,
        ).grid(row=0, column=1, padx=(0, 3))

        ttk.Button(
            nb_url_row,
            text="删此条",
            style="Small.TButton",
            command=self.remove_current_notebook_history,
            width=6,
        ).grid(row=0, column=2, padx=(0, 3))

        ttk.Button(
            nb_url_row,
            text="清空",
            style="Small.TButton",
            command=self.clear_notebook_url,
            width=5,
        ).grid(row=0, column=3)

        ttk.Checkbutton(
            nb_card,
            text="抢卡时绑定目标笔记本会话（打开即自动接入，推荐）",
            variable=self.bind_notebook_session_var,
            style="Surface.TCheckbutton",
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(6, 2))

        auth_idx_row = ttk.Frame(nb_card, style="Surface.TFrame")
        auth_idx_row.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(2, 4))
        ttk.Label(
            auth_idx_row,
            text="Google 账号索引 (--authuser):",
            style="Surface.TLabel",
        ).pack(side="left", padx=(0, 6))
        ttk.Entry(
            auth_idx_row,
            textvariable=self.colab_authuser_var,
            width=6,
        ).pack(side="left", padx=(0, 6))
        ttk.Label(
            auth_idx_row,
            text="可选（0/1，防串号）",
            style="Muted.TLabel",
        ).pack(side="left")

        ttk.Separator(nb_card, orient="horizontal").grid(
            row=4, column=0, columnspan=3, sticky="ew", pady=(4, 6)
        )

        ttk.Checkbutton(
            nb_card,
            text="抢卡成功后自动运行笔记",
            variable=self.auto_run_notebook_var,
            style="Surface.TCheckbutton",
        ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(0, 4))

        mode_row = ttk.Frame(nb_card, style="Surface.TFrame")
        mode_row.grid(row=6, column=0, columnspan=3, sticky="ew", pady=(0, 4))
        mode_row.columnconfigure(1, weight=1)
        ttk.Label(mode_row, text="运行方式:", style="Surface.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 8)
        )
        self.auto_run_mode_combo = ttk.Combobox(
            mode_row,
            textvariable=self.auto_run_mode_label_var,
            values=list(cfg_mod.AUTO_RUN_MODE_LABELS.values()),
            state="readonly",
        )
        self.auto_run_mode_combo.grid(row=0, column=1, sticky="ew")

        cell_scope_row = ttk.Frame(nb_card, style="Surface.TFrame")
        cell_scope_row.grid(row=7, column=0, columnspan=3, sticky="ew", pady=(0, 4))
        cell_scope_row.columnconfigure(1, weight=1)
        ttk.Label(cell_scope_row, text="自动运行单元:", style="Surface.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 6)
        )
        self.auto_run_cell_scope_combo = ttk.Combobox(
            cell_scope_row,
            textvariable=self.auto_run_cell_scope_var,
            values=list(cfg_mod.AUTO_RUN_CELL_SCOPE_LABELS.values()),
            state="readonly",
            width=15,
        )
        self.auto_run_cell_scope_combo.grid(row=0, column=1, sticky="ew", padx=(0, 4))
        self.auto_run_cell_scope_combo.bind(
            "<<ComboboxSelected>>",
            lambda _e: self._sync_auto_run_cell_scope_ui(),
        )
        self.auto_run_cells_entry = ttk.Entry(
            cell_scope_row,
            textvariable=self.auto_run_cells_var,
            width=9,
            state="disabled",
        )
        self.auto_run_cells_entry.grid(row=0, column=2, padx=(0, 4))
        ttk.Button(
            cell_scope_row,
            text="选择...",
            style="Small.TButton",
            command=self._choose_auto_run_cells_dialog,
            width=6,
        ).grid(row=0, column=3)

        ttk.Label(
            nb_card,
            text="本地/云端笔记路径 (.ipynb/.py):",
            style="Surface.TLabel",
        ).grid(row=8, column=0, columnspan=3, sticky="w", pady=(2, 2))

        path_row = ttk.Frame(nb_card, style="Surface.TFrame")
        path_row.grid(row=9, column=0, columnspan=3, sticky="ew", pady=(0, 4))
        path_row.columnconfigure(0, weight=1)
        ttk.Entry(
            path_row,
            textvariable=self.auto_run_notebook_path_var,
            width=16,
        ).grid(row=0, column=0, sticky="ew", padx=(0, 4))
        ttk.Button(
            path_row,
            text="浏览...",
            style="Small.TButton",
            command=self._browse_auto_run_notebook,
            width=6,
        ).grid(row=0, column=1, padx=(0, 3))
        ttk.Button(
            path_row,
            text="参数...",
            style="Small.TButton",
            command=self._open_notebook_params_dialog,
            width=6,
        ).grid(row=0, column=2, padx=(0, 3))
        ttk.Button(
            path_row,
            text="清空",
            style="Small.TButton",
            command=self.clear_auto_run_notebook_path,
            width=5,
        ).grid(row=0, column=3)

        timeout_row = ttk.Frame(nb_card, style="Surface.TFrame")
        timeout_row.grid(row=10, column=0, columnspan=3, sticky="ew", pady=(0, 4))
        ttk.Label(
            timeout_row,
            text="无输出超时(秒):",
            style="Surface.TLabel",
        ).pack(side="left", padx=(0, 6))
        ttk.Spinbox(
            timeout_row,
            from_=0,
            to=7200,
            increment=30,
            textvariable=self.auto_run_timeout_var,
            width=8,
        ).pack(side="left", padx=(0, 8))
        ttk.Label(
            timeout_row,
            text="有实时进度自动续期 | 0=不限",
            style="Muted.TLabel",
        ).pack(side="left")

        ttk.Checkbutton(
            nb_card,
            text="单单元报错时继续运行后续单元",
            variable=self.auto_run_continue_on_error_var,
            style="Surface.TCheckbutton",
        ).grid(row=11, column=0, columnspan=3, sticky="w", pady=(0, 2))

        ttk.Checkbutton(
            nb_card,
            text="抢卡成功/内核执行时弹出独立调试展示窗口（推荐）",
            variable=self.auto_run_debug_window_var,
            style="Surface.TCheckbutton",
        ).grid(row=12, column=0, columnspan=3, sticky="w", pady=(0, 4))

        us_row = ttk.Frame(nb_card, style="Surface.TFrame")
        us_row.grid(row=13, column=0, columnspan=3, sticky="ew", pady=(2, 4))
        ttk.Button(
            us_row,
            text="复制油猴脚本",
            style="Small.TButton",
            command=self.copy_autorun_userscript_action,
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            us_row,
            text="导出油猴脚本...",
            style="Small.TButton",
            command=self.export_autorun_userscript_dialog,
        ).pack(side="left")

        ttk.Label(
            nb_card,
            text=(
                "操作提示：\n"
                "• 抢卡成功后自动运行：按此处设置的「运行方式」与「自动运行单元」范围自动触发执行；\n"
                "• 手动选中已有会话：点击「查看笔记运行情况」或「🌐 网页打开」仅查看/接入运行环境，不会重复触发全本自动运行；\n"
                "• 私有 Google Drive 链接请选「浏览器油猴脚本」或填写本地 .ipynb 路径。"
            ),
            style="Muted.TLabel",
            wraplength=390,
            justify="left",
        ).grid(row=14, column=0, columnspan=3, sticky="w", pady=(2, 0))

        # 3. Anti-flag throttling & schedule polling
        sched_card = ttk.LabelFrame(
            page, text="③ 防风控节流与时段轮询", padding=(10, 8)
        )
        sched_card.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        sched_card.columnconfigure(1, weight=1)

        rhythm_bar = ttk.Frame(sched_card, style="Surface.TFrame")
        rhythm_bar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        for col_idx, profile_name in enumerate(
            ("稳健防风控(推荐)", "均衡模式", "标准快速")
        ):
            rhythm_bar.columnconfigure(col_idx, weight=1)
            ttk.Button(
                rhythm_bar,
                text=profile_name,
                style="Compact.TButton",
                command=lambda n=profile_name: self.apply_anti_flag_profile_by_name(n),
            ).grid(
                row=0,
                column=col_idx,
                sticky="ew",
                padx=(0, 4 if col_idx < 2 else 0),
            )

        ttk.Label(
            sched_card,
            textvariable=self.rhythm_estimate_var,
            style="Muted.TLabel",
            wraplength=390,
            justify="left",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 4))

        ttk.Checkbutton(
            sched_card,
            text="启用防风控节流守护",
            variable=self.anti_flag_guard_var,
            style="Surface.TCheckbutton",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(0, 3))

        ttk.Label(
            sched_card, text="型号间随机间隔基准(秒):", style="Surface.TLabel"
        ).grid(row=3, column=0, sticky="w", pady=2, padx=(0, 10))
        ttk.Spinbox(
            sched_card,
            from_=0,
            to=60,
            increment=0.5,
            textvariable=self.inter_gpu_delay_var,
            width=10,
        ).grid(row=3, column=1, sticky="w", pady=2)

        ttk.Checkbutton(
            sched_card,
            text="连续失败自适应指数退避",
            variable=self.adaptive_backoff_var,
            style="Surface.TCheckbutton",
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(2, 2))

        anti_grid = ttk.Frame(sched_card, style="Surface.TFrame")
        anti_grid.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        anti_grid.columnconfigure(1, weight=1)
        anti_grid.columnconfigure(3, weight=1)

        ttk.Label(anti_grid, text="最大退避上限(秒):", style="Surface.TLabel").grid(
            row=0, column=0, sticky="w", pady=2, padx=(0, 6)
        )
        ttk.Spinbox(
            anti_grid,
            from_=0,
            to=3600,
            increment=30,
            textvariable=self.max_backoff_var,
            width=7,
        ).grid(row=0, column=1, sticky="w", pady=2, padx=(0, 8))

        ttk.Label(anti_grid, text="单型号冷却时长(秒):", style="Surface.TLabel").grid(
            row=0, column=2, sticky="w", pady=2, padx=(0, 6)
        )
        ttk.Spinbox(
            anti_grid,
            from_=0,
            to=3600,
            increment=30,
            textvariable=self.gpu_cooldown_var,
            width=7,
        ).grid(row=0, column=3, sticky="w", pady=2)

        ttk.Label(anti_grid, text="滚动1小时尝试上限:", style="Surface.TLabel").grid(
            row=1, column=0, sticky="w", pady=2, padx=(0, 6)
        )
        ttk.Spinbox(
            anti_grid,
            from_=0,
            to=600,
            increment=10,
            textvariable=self.max_attempts_per_hour_var,
            width=7,
        ).grid(row=1, column=1, sticky="w", pady=2)

        ttk.Separator(sched_card, orient="horizontal").grid(
            row=6, column=0, columnspan=2, sticky="ew", pady=(4, 6)
        )

        ttk.Checkbutton(
            sched_card,
            text="启用北京时间运行窗口限制",
            variable=self.enable_windows_var,
            style="Surface.TCheckbutton",
        ).grid(row=7, column=0, columnspan=2, sticky="w", pady=(0, 4))

        ttk.Label(sched_card, text="运行窗口 (UTC+8):", style="Surface.TLabel").grid(
            row=8, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        ttk.Entry(sched_card, textvariable=self.windows_spec_var).grid(
            row=8, column=1, sticky="ew", pady=3
        )

        preset_btn_frame = ttk.Frame(sched_card, style="Surface.TFrame")
        preset_btn_frame.grid(row=9, column=0, columnspan=2, sticky="ew", pady=(4, 6))
        for idx, (label, spec) in enumerate(cfg_mod.WINDOW_PRESETS):
            btn = ttk.Button(
                preset_btn_frame,
                text=label,
                style="Small.TButton",
                command=lambda s=spec: self._apply_window_preset(s),
            )
            btn.grid(row=idx // 2, column=idx % 2, sticky="ew", padx=(0, 6), pady=2)
            preset_btn_frame.columnconfigure(idx % 2, weight=1)

        ttk.Label(sched_card, text="轮询间隔 (秒):", style="Surface.TLabel").grid(
            row=10, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        ttk.Spinbox(
            sched_card,
            from_=1,
            to=3600,
            increment=5,
            textvariable=self.interval_var,
            width=12,
        ).grid(row=10, column=1, sticky="w", pady=3)

        ttk.Label(
            sched_card,
            text="轮询随机抖动上限 (秒):",
            style="Surface.TLabel",
        ).grid(row=11, column=0, sticky="w", pady=3, padx=(0, 10))
        ttk.Spinbox(
            sched_card,
            from_=0,
            to=600,
            increment=1,
            textvariable=self.poll_jitter_var,
            width=12,
        ).grid(row=11, column=1, sticky="w", pady=3)

        ttk.Label(
            sched_card,
            text="单次分配失败重试 (ASSIGN_RETRIES):",
            style="Surface.TLabel",
        ).grid(row=12, column=0, sticky="w", pady=3, padx=(0, 10))
        ttk.Spinbox(
            sched_card,
            from_=0,
            to=10,
            textvariable=self.assign_retries_var,
            width=12,
        ).grid(row=12, column=1, sticky="w", pady=3)

        # 4. Allocation behavior & burn-rate warning
        alloc_card = ttk.LabelFrame(
            page, text="④ 分配行为与成本预警", padding=(10, 8)
        )
        alloc_card.grid(row=3, column=0, sticky="ew")
        alloc_card.columnconfigure(1, weight=1)

        ttk.Checkbutton(
            alloc_card,
            text="跳过服务端已占用型号",
            variable=self.skip_occupied_var,
            style="Surface.TCheckbutton",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 3))

        ttk.Checkbutton(
            alloc_card,
            text="申请高内存规格 (--high-mem)",
            variable=self.high_mem_var,
            style="Surface.TCheckbutton",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 3))

        ttk.Checkbutton(
            alloc_card,
            text="复用云端已有匹配会话 (--reuse-existing)",
            variable=self.reuse_existing_var,
            style="Surface.TCheckbutton",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(0, 3))

        ttk.Checkbutton(
            alloc_card,
            text="502/503/429 等可重试错误后核对云端",
            variable=self.reconcile_retryable_var,
            style="Surface.TCheckbutton",
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(0, 2))

        ttk.Label(alloc_card, text="  核对延迟 (秒):", style="Surface.TLabel").grid(
            row=4, column=0, sticky="w", pady=2, padx=(12, 10)
        )
        ttk.Spinbox(
            alloc_card,
            from_=0,
            to=120,
            increment=1,
            textvariable=self.reconcile_delay_var,
            width=10,
        ).grid(row=4, column=1, sticky="w", pady=2)

        ttk.Checkbutton(
            alloc_card,
            text="目标型号均无卡时回退申请 CPU",
            variable=self.allow_cpu_fallback_var,
            style="Surface.TCheckbutton",
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(2, 3))

        ttk.Checkbutton(
            alloc_card,
            text="启动前高消耗费率与低余额预警",
            variable=self.warn_high_burn_rate_var,
            style="Surface.TCheckbutton",
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(0, 2))

        ttk.Label(alloc_card, text="  低余额预警阈值 (CU):", style="Surface.TLabel").grid(
            row=7, column=0, sticky="w", pady=2, padx=(12, 10)
        )
        ttk.Spinbox(
            alloc_card,
            from_=0,
            to=10000,
            increment=1,
            textvariable=self.low_ccu_warn_var,
            width=10,
        ).grid(row=7, column=1, sticky="w", pady=2)

        ttk.Label(alloc_card, text="目标新抢数量:", style="Surface.TLabel").grid(
            row=8, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        ttk.Spinbox(
            alloc_card,
            from_=1,
            to=10,
            textvariable=self.target_count_var,
            width=10,
        ).grid(row=8, column=1, sticky="w", pady=3)

        ttk.Label(alloc_card, text="会话名前缀:", style="Surface.TLabel").grid(
            row=9, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        prefix_row = ttk.Frame(alloc_card, style="Surface.TFrame")
        prefix_row.grid(row=9, column=1, sticky="ew", pady=3)
        prefix_row.columnconfigure(0, weight=1)
        ttk.Entry(prefix_row, textvariable=self.session_prefix_var).grid(
            row=0, column=0, sticky="ew"
        )
        ttk.Label(prefix_row, text="留空自动", style="Muted.TLabel").grid(
            row=0, column=1, sticky="w", padx=(8, 0)
        )

    def _build_notify_tab(self) -> None:
        page = self._make_tab_page("通知与自动化")

        # 1. Local actions
        local_card = ttk.LabelFrame(
            page, text="① 成功动作与本地提醒", padding=(10, 8)
        )
        local_card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        local_card.columnconfigure(1, weight=1)

        ttk.Checkbutton(
            local_card,
            text="抢到后自动在默认浏览器打开直连链接",
            variable=self.open_browser_var,
            style="Surface.TCheckbutton",
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=2)

        ttk.Checkbutton(
            local_card,
            text="抢到后自动复制直连链接到剪贴板",
            variable=self.copy_url_var,
            style="Surface.TCheckbutton",
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=2)

        ttk.Checkbutton(
            local_card,
            text="Windows 桌面通知 (Toast / 气泡)",
            variable=self.desktop_notify_var,
            style="Surface.TCheckbutton",
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=2)

        ttk.Checkbutton(
            local_card,
            text="抢卡成功置顶弹窗提醒",
            variable=self.popup_alert_var,
            style="Surface.TCheckbutton",
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=2)

        sound_row = ttk.Frame(local_card, style="Surface.TFrame")
        sound_row.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(4, 0))

        ttk.Checkbutton(
            sound_row,
            text="声音提醒",
            variable=self.sound_var,
            style="Surface.TCheckbutton",
        ).pack(side="left", padx=(0, 10))

        ttk.Label(sound_row, text="音效模式:", style="Surface.TLabel").pack(
            side="left", padx=(0, 6)
        )
        self.sound_mode_combo = ttk.Combobox(
            sound_row,
            textvariable=self.sound_mode_label_var,
            values=list(cfg_mod.SOUND_MODE_LABELS.values()),
            state="readonly",
            width=15,
        )
        self.sound_mode_combo.pack(side="left", padx=(0, 8))

        ttk.Button(
            sound_row,
            text="试听",
            style="Small.TButton",
            command=self._preview_sound,
            width=7,
        ).pack(side="left")

        voice_row = ttk.Frame(local_card, style="Surface.TFrame")
        voice_row.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(6, 2))

        ttk.Checkbutton(
            voice_row,
            text="Windows 语音播报提醒 (TTS)",
            variable=self.voice_notify_var,
            style="Surface.TCheckbutton",
        ).pack(side="left", padx=(0, 10))

        ttk.Button(
            voice_row,
            text="试听语音",
            style="Small.TButton",
            command=self.preview_voice,
            width=10,
        ).pack(side="left")

        ttk.Label(local_card, text="语音播报文本模板:", style="Surface.TLabel").grid(
            row=6, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        ttk.Entry(local_card, textvariable=self.voice_text_template_var).grid(
            row=6, column=1, columnspan=2, sticky="ew", pady=3
        )
        ttk.Label(
            local_card,
            text="可用占位符: {gpu} {session} {endpoint} {time}",
            style="Muted.TLabel",
        ).grid(row=7, column=1, columnspan=2, sticky="w", pady=(0, 2))

        # 2. Post-grab automation pipeline
        post_grab_card = ttk.LabelFrame(
            page, text="② 抢卡后自动化流水线（可选）", padding=(10, 8)
        )
        post_grab_card.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        post_grab_card.columnconfigure(1, weight=1)

        ttk.Checkbutton(
            post_grab_card,
            text="自动挂载 Google Drive (--mount-drive)",
            variable=self.post_grab_mount_drive_var,
            style="Surface.TCheckbutton",
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 3))

        ttk.Label(post_grab_card, text="挂载路径:", style="Surface.TLabel").grid(
            row=1, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        ttk.Entry(post_grab_card, textvariable=self.drive_mount_path_var).grid(
            row=1, column=1, columnspan=2, sticky="ew", pady=3
        )

        ttk.Label(
            post_grab_card, text="自动安装依赖包 (--post-install):", style="Surface.TLabel"
        ).grid(row=2, column=0, sticky="w", pady=3, padx=(0, 10))
        ttk.Entry(
            post_grab_card, textvariable=self.post_grab_install_packages_var
        ).grid(row=2, column=1, columnspan=2, sticky="ew", pady=3)
        ttk.Label(
            post_grab_card,
            text="多个包名用逗号或空格分隔",
            style="Muted.TLabel",
        ).grid(row=3, column=1, columnspan=2, sticky="w", pady=(0, 3))

        ttk.Label(
            post_grab_card, text="自动执行本地脚本 (--post-exec):", style="Surface.TLabel"
        ).grid(row=4, column=0, sticky="w", pady=3, padx=(0, 10))
        ttk.Entry(
            post_grab_card, textvariable=self.post_grab_exec_script_var, width=14
        ).grid(row=4, column=1, sticky="ew", pady=3, padx=(0, 6))
        ttk.Button(
            post_grab_card,
            text="浏览...",
            style="Small.TButton",
            command=self._browse_post_exec_script,
            width=8,
        ).grid(row=4, column=2, pady=3)

        ttk.Label(post_grab_card, text="超时 (秒):", style="Surface.TLabel").grid(
            row=5, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        ttk.Spinbox(
            post_grab_card,
            from_=0,
            to=3600,
            increment=30,
            textvariable=self.post_grab_exec_timeout_var,
            width=12,
        ).grid(row=5, column=1, sticky="w", pady=3)

        # 3. Webhook push
        webhook_card = ttk.LabelFrame(
            page, text="③ Webhook 远程推送", padding=(10, 8)
        )
        webhook_card.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        webhook_card.columnconfigure(1, weight=1)

        ttk.Checkbutton(
            webhook_card,
            text="启用 Webhook 远程推送",
            variable=self.enable_webhook_var,
            style="Surface.TCheckbutton",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))

        ttk.Label(webhook_card, text="推送渠道:", style="Surface.TLabel").grid(
            row=1, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        self.webhook_provider_combo = ttk.Combobox(
            webhook_card,
            textvariable=self.webhook_provider_label_var,
            values=list(cfg_mod.WEBHOOK_PROVIDER_LABELS.values()),
            state="readonly",
        )
        self.webhook_provider_combo.grid(row=1, column=1, sticky="ew", pady=3)
        self.webhook_provider_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._update_webhook_hint()
        )

        ttk.Label(webhook_card, text="Webhook URL:", style="Surface.TLabel").grid(
            row=2, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        ttk.Entry(webhook_card, textvariable=self.webhook_url_var).grid(
            row=2, column=1, sticky="ew", pady=3
        )

        ttk.Label(
            webhook_card,
            textvariable=self.webhook_hint_var,
            style="Muted.TLabel",
            wraplength=385,
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(2, 4))

        ttk.Label(webhook_card, text="Telegram Chat ID:", style="Surface.TLabel").grid(
            row=4, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        ttk.Entry(webhook_card, textvariable=self.telegram_chat_id_var).grid(
            row=4, column=1, sticky="ew", pady=3
        )

        # 4. Custom command & title template
        cmd_card = ttk.LabelFrame(
            page, text="④ 自定义命令与标题模板", padding=(10, 8)
        )
        cmd_card.grid(row=3, column=0, sticky="ew", pady=(0, 10))
        cmd_card.columnconfigure(1, weight=1)

        ttk.Checkbutton(
            cmd_card,
            text="启用自定义通知命令",
            variable=self.enable_notify_cmd_var,
            style="Surface.TCheckbutton",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))

        ttk.Label(cmd_card, text="通知命令:", style="Surface.TLabel").grid(
            row=1, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        ttk.Entry(cmd_card, textvariable=self.notify_cmd_var).grid(
            row=1, column=1, sticky="ew", pady=3
        )

        ttk.Label(
            cmd_card,
            text="环境变量: COLAB_GRAB_GPU / SESSION / ENDPOINT / URL / TITLE / MESSAGE",
            style="Muted.TLabel",
            wraplength=385,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(2, 6))

        ttk.Label(cmd_card, text="通知标题模板:", style="Surface.TLabel").grid(
            row=3, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        ttk.Entry(cmd_card, textvariable=self.notify_title_template_var).grid(
            row=3, column=1, sticky="ew", pady=3
        )
        ttk.Label(
            cmd_card,
            text="可用占位符: {gpu} {session} {endpoint} {time}",
            style="Muted.TLabel",
        ).grid(row=4, column=1, sticky="w", pady=(2, 0))

        ttk.Button(
            page,
            text="立即测试已选通知方式",
            style="Small.TButton",
            command=self.test_notifications,
        ).grid(row=4, column=0, sticky="w")

    def _build_links_advanced_tab(self) -> None:
        page = self._make_tab_page("守护与高级")

        # 1. Keep-alive, idle guard, verified stop
        ops_card = ttk.LabelFrame(
            page, text="① 会话保活、算力防空烧与真关机（可选）", padding=(10, 8)
        )
        ops_card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        ops_card.columnconfigure(1, weight=1)

        ttk.Checkbutton(
            ops_card,
            text="释放会话后云端二次核验（真关机）",
            variable=self.verify_stop_on_server_var,
            style="Surface.TCheckbutton",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=2)

        ttk.Checkbutton(
            ops_card,
            text="允许直接解绑 [?] 孤儿会话",
            variable=self.allow_orphan_unassign_var,
            style="Surface.TCheckbutton",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 4))

        ttk.Checkbutton(
            ops_card,
            text="抢卡成功后自动开启保活心跳",
            variable=self.enable_keep_alive_var,
            style="Surface.TCheckbutton",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(2, 2))

        ttk.Label(ops_card, text="  心跳间隔 (分钟):", style="Surface.TLabel").grid(
            row=3, column=0, sticky="w", pady=2, padx=(12, 10)
        )
        ttk.Spinbox(
            ops_card,
            from_=1,
            to=120,
            increment=1,
            textvariable=self.keep_alive_interval_min_var,
            width=10,
        ).grid(row=3, column=1, sticky="w", pady=2)

        ttk.Checkbutton(
            ops_card,
            text="保活确认会话已释放时自动重新抢卡",
            variable=self.auto_regrab_on_disconnect_var,
            style="Surface.TCheckbutton",
        ).grid(row=4, column=0, columnspan=2, sticky="w", padx=(14, 0), pady=(0, 2))

        ttk.Checkbutton(
            ops_card,
            text="抢卡成功后自动开启防空烧监护",
            variable=self.enable_idle_guard_var,
            style="Surface.TCheckbutton",
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(4, 2))

        idle_params = ttk.Frame(ops_card, style="Surface.TFrame")
        idle_params.grid(row=6, column=0, columnspan=2, sticky="ew", padx=(14, 0), pady=2)
        idle_params.columnconfigure(1, weight=1)
        idle_params.columnconfigure(3, weight=1)

        ttk.Label(idle_params, text="检测间隔(秒):", style="Surface.TLabel").grid(
            row=0, column=0, sticky="w", pady=2, padx=(0, 6)
        )
        ttk.Spinbox(
            idle_params,
            from_=5,
            to=3600,
            increment=5,
            textvariable=self.idle_poll_interval_sec_var,
            width=6,
        ).grid(row=0, column=1, sticky="w", pady=2, padx=(0, 10))

        ttk.Label(idle_params, text="利用率阈值(%):", style="Surface.TLabel").grid(
            row=0, column=2, sticky="w", pady=2, padx=(0, 6)
        )
        ttk.Spinbox(
            idle_params,
            from_=0,
            to=100,
            increment=1,
            textvariable=self.idle_gpu_util_pct_var,
            width=6,
        ).grid(row=0, column=3, sticky="w", pady=2)

        ttk.Label(idle_params, text="功耗阈值(W, 0=自动):", style="Surface.TLabel").grid(
            row=1, column=0, sticky="w", pady=2, padx=(0, 6)
        )
        ttk.Spinbox(
            idle_params,
            from_=0,
            to=1000,
            increment=5,
            textvariable=self.idle_power_watts_var,
            width=6,
        ).grid(row=1, column=1, sticky="w", pady=2, padx=(0, 10))

        ttk.Label(idle_params, text="预警(分钟):", style="Surface.TLabel").grid(
            row=1, column=2, sticky="w", pady=2, padx=(0, 6)
        )
        ttk.Spinbox(
            idle_params,
            from_=1,
            to=1440,
            increment=1,
            textvariable=self.idle_alert_minutes_var,
            width=6,
        ).grid(row=1, column=3, sticky="w", pady=2)

        ttk.Label(idle_params, text="熔断(分钟):", style="Surface.TLabel").grid(
            row=2, column=0, sticky="w", pady=2, padx=(0, 6)
        )
        ttk.Spinbox(
            idle_params,
            from_=1,
            to=1440,
            increment=1,
            textvariable=self.idle_stop_minutes_var,
            width=6,
        ).grid(row=2, column=1, sticky="w", pady=2)

        ttk.Checkbutton(
            ops_card,
            text="达到熔断时长后自动执行云端核验关机",
            variable=self.idle_auto_stop_var,
            style="Surface.TCheckbutton",
        ).grid(row=7, column=0, columnspan=2, sticky="w", pady=(4, 0))

        # 2. Timeouts & CLI advanced options
        cli_adv_card = ttk.LabelFrame(
            page, text="② 超时与 CLI 高级选项", padding=(10, 8)
        )
        cli_adv_card.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        cli_adv_card.columnconfigure(1, weight=1)

        ttk.Label(
            cli_adv_card,
            text="重试退避秒数 (RETRY_BACKOFF):",
            style="Surface.TLabel",
        ).grid(row=0, column=0, sticky="w", pady=3, padx=(0, 10))
        ttk.Entry(cli_adv_card, textvariable=self.retry_backoff_var, width=16).grid(
            row=0, column=1, columnspan=2, sticky="w", pady=3
        )

        ttk.Label(
            cli_adv_card, text="HTTP 请求超时 (留空默认):", style="Surface.TLabel"
        ).grid(row=1, column=0, sticky="w", pady=3, padx=(0, 10))
        ttk.Entry(cli_adv_card, textvariable=self.request_timeout_var, width=16).grid(
            row=1, column=1, columnspan=2, sticky="w", pady=3
        )

        ttk.Label(
            cli_adv_card, text="单次子进程超时 (秒):", style="Surface.TLabel"
        ).grid(row=2, column=0, sticky="w", pady=3, padx=(0, 10))
        ttk.Entry(
            cli_adv_card, textvariable=self.subprocess_timeout_var, width=16
        ).grid(row=2, column=1, columnspan=2, sticky="w", pady=3)

        ttk.Separator(cli_adv_card, orient="horizontal").grid(
            row=3, column=0, columnspan=3, sticky="ew", pady=(4, 6)
        )

        ttk.Label(cli_adv_card, text="认证模式 (--auth):", style="Surface.TLabel").grid(
            row=4, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        self.auth_mode_combo = ttk.Combobox(
            cli_adv_card,
            textvariable=self.auth_mode_label_var,
            values=[label for label, _ in AUTH_OPTIONS],
            state="readonly",
            width=18,
        )
        self.auth_mode_combo.grid(row=4, column=1, columnspan=2, sticky="w", pady=3)
        self.auth_mode_combo.bind("<<ComboboxSelected>>", self._on_auth_mode_selected)

        ttk.Label(
            cli_adv_card,
            text="普通个人账号选「默认(空)」或「oauth2」；adc 仅用于已配置 gcloud ADC 的云环境。",
            style="Muted.TLabel",
            wraplength=390,
            justify="left",
        ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(0, 4))

        ttk.Label(
            cli_adv_card, text="会话状态文件 (--config):", style="Surface.TLabel"
        ).grid(row=6, column=0, sticky="w", pady=3, padx=(0, 10))
        ttk.Entry(cli_adv_card, textvariable=self.cli_config_path_var, width=14).grid(
            row=6, column=1, sticky="ew", pady=3, padx=(0, 6)
        )
        ttk.Button(
            cli_adv_card,
            text="浏览...",
            style="Small.TButton",
            command=self._browse_cli_config_file,
            width=8,
        ).grid(row=6, column=2, pady=3)

        ttk.Label(
            cli_adv_card, text="colab 可执行文件 (--colab-bin):", style="Surface.TLabel"
        ).grid(row=7, column=0, sticky="w", pady=3, padx=(0, 10))
        ttk.Entry(cli_adv_card, textvariable=self.colab_bin_var, width=14).grid(
            row=7, column=1, sticky="ew", pady=3, padx=(0, 6)
        )
        ttk.Button(
            cli_adv_card,
            text="浏览...",
            style="Small.TButton",
            command=self._browse_colab_bin,
            width=8,
        ).grid(row=7, column=2, pady=3)

        # 3. Equivalent CLI preview
        preview_card = ttk.LabelFrame(
            page, text="③ 实时等效 CLI 命令预览", padding=(10, 8)
        )
        preview_card.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        preview_card.columnconfigure(0, weight=1)

        self.cli_preview_text = tk.Text(
            preview_card,
            height=4,
            width=40,
            wrap="word",
            undo=False,
            font=(MONO_FONT_FAMILY, 9),
            state="disabled",
            relief="solid",
            bd=1,
            padx=8,
            pady=6,
            highlightthickness=0,
        )
        self.cli_preview_text.grid(row=0, column=0, sticky="ew", pady=(0, 6))

        ttk.Button(
            preview_card,
            text="复制命令",
            style="Small.TButton",
            command=self.copy_cli_preview,
        ).grid(row=1, column=0, sticky="e")

        # 4. Prerequisite & troubleshooting guide (must remain on index 2 tab)
        guide_card = ttk.LabelFrame(
            page, text="④ 前置准备与故障排查说明", padding=(10, 8)
        )
        guide_card.grid(row=3, column=0, sticky="ew")
        guide_card.columnconfigure(0, weight=1)

        ttk.Label(
            guide_card,
            text=(
                "• 免密钥内核通道：健康探针、GPU 遥测、保活心跳与防空烧在缺少 SSH 密钥时会自动通过 colab exec 内核通道执行，开箱即用。\n"
                "• 自动运行笔记：Google Colab 网页端无原生自动运行 URL 参数。推荐「内核直接执行」通过 colab exec 运行本地 .ipynb/.py、VM 路径（/content/ /drive/）或公开 GitHub 链接；私有 Drive 链接受 drive.file 权限限制时，请选本地副本、先挂载 Drive 或使用「油猴脚本 (#colab_auto_run=1)」。\n"
                "• 防风控保护：遇 429/Usage Limit/CAPTCHA 立即中止本轮并指数退避；遇 412/并发上限自动对该型号启用长冷却并错峰重试。\n"
                "• 独立 SSH 终端：需本机具备 OpenSSH (ssh) 与 Ed25519/ECDSA 公钥（不支持 RSA id_rsa）。可点击右侧「SSH 密钥」一键生成；「SSH 终端」已内置 HTTP 403 Origin 补丁。\n"
                "• 常见排查：① OAuth 失效/401 请点「OAuth 登录」；② 孤儿 [?] 会话请先「刷新」或「释放会话」；"
                "③ nvidia-smi 仅 GPU 可用；④ 超时/502/503 请核查代理并运行「环境自检」。"
            ),
            style="Muted.TLabel",
            wraplength=390,
            justify="left",
        ).grid(row=0, column=0, sticky="w")

    def _build_personalization_tab(self) -> None:
        page = self._make_tab_page("配置方案与界面")

        # 1. Named profiles manager (topmost for quick switching)
        profiles_card = ttk.LabelFrame(
            page,
            text="① 命名配置方案（另存为新名称 / 切换 / 重命名 / 删除）",
            padding=(10, 8),
        )
        profiles_card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        profiles_card.columnconfigure(1, weight=1)

        ttk.Label(profiles_card, text="当前激活:", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 4), padx=(0, 8)
        )
        ttk.Label(
            profiles_card, textvariable=self.active_profile_var, style="Surface.TLabel"
        ).grid(row=0, column=1, columnspan=2, sticky="w", pady=(0, 4))

        ttk.Label(profiles_card, text="已保存方案:", style="Surface.TLabel").grid(
            row=1, column=0, sticky="w", pady=3, padx=(0, 8)
        )
        self.profile_combo = ttk.Combobox(
            profiles_card,
            textvariable=self.selected_profile_var,
            values=[],
            state="readonly",
        )
        self.profile_combo.grid(row=1, column=1, sticky="ew", pady=3, padx=(0, 6))
        ttk.Button(
            profiles_card,
            text="刷新列表",
            style="Small.TButton",
            command=self.refresh_profiles_list,
            width=9,
        ).grid(row=1, column=2, pady=3)

        prof_btn_grid = ttk.Frame(profiles_card, style="Surface.TFrame")
        prof_btn_grid.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        for col in range(2):
            prof_btn_grid.columnconfigure(col, weight=1)

        ttk.Button(
            prof_btn_grid,
            text="加载选中",
            style="Small.TButton",
            command=self.load_selected_profile,
        ).grid(row=0, column=0, sticky="ew", padx=(0, 6), pady=3)
        ttk.Button(
            prof_btn_grid,
            text="另存为新名称...",
            style="Small.TButton",
            command=self.save_config_as_new_name_dialog,
        ).grid(row=0, column=1, sticky="ew", pady=3)
        ttk.Button(
            prof_btn_grid,
            text="重命名...",
            style="Small.TButton",
            command=self.rename_selected_profile_dialog,
        ).grid(row=1, column=0, sticky="ew", padx=(0, 6), pady=3)
        ttk.Button(
            prof_btn_grid,
            text="删除配置",
            style="Small.TButton",
            command=self.delete_selected_profile,
        ).grid(row=1, column=1, sticky="ew", pady=3)

        # 2. Config file management
        cfg_card = ttk.LabelFrame(page, text="② 配置文件管理", padding=(10, 8))
        cfg_card.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        cfg_card.columnconfigure(0, weight=1)

        ttk.Label(cfg_card, text="当前配置文件路径:", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(
            cfg_card,
            textvariable=self.config_path_var,
            style="Surface.TLabel",
            wraplength=385,
        ).grid(row=1, column=0, sticky="w", pady=(2, 8))

        btn_grid = ttk.Frame(cfg_card, style="Surface.TFrame")
        btn_grid.grid(row=2, column=0, sticky="ew")
        for col in range(2):
            btn_grid.columnconfigure(col, weight=1)

        ttk.Button(
            btn_grid,
            text="立即保存配置",
            style="Small.TButton",
            command=self.save_current_config,
        ).grid(row=0, column=0, sticky="ew", padx=(0, 6), pady=3)
        ttk.Button(
            btn_grid,
            text="导入配置...",
            style="Small.TButton",
            command=self.import_config_dialog,
        ).grid(row=0, column=1, sticky="ew", pady=3)
        ttk.Button(
            btn_grid,
            text="导出配置...",
            style="Small.TButton",
            command=self.export_config_dialog,
        ).grid(row=1, column=0, sticky="ew", padx=(0, 6), pady=3)
        ttk.Button(
            btn_grid,
            text="恢复默认设置",
            style="Small.TButton",
            command=self.reset_to_defaults,
        ).grid(row=1, column=1, sticky="ew", pady=3)

        # 3. UI & log personalization
        ui_card = ttk.LabelFrame(
            page, text="③ 界面与日志个性化", padding=(10, 8)
        )
        ui_card.grid(row=2, column=0, sticky="ew")
        ui_card.columnconfigure(1, weight=1)

        ttk.Label(ui_card, text="界面主题:", style="Surface.TLabel").grid(
            row=0, column=0, sticky="w", pady=4, padx=(0, 10)
        )
        theme_row = ttk.Frame(ui_card, style="Surface.TFrame")
        theme_row.grid(row=0, column=1, sticky="w", pady=4)
        ttk.Radiobutton(
            theme_row,
            text="浅色现代 (light)",
            value="light",
            variable=self.theme_var,
            style="Surface.TRadiobutton",
            command=lambda: self.apply_theme("light"),
        ).pack(side="left", padx=(0, 14))
        ttk.Radiobutton(
            theme_row,
            text="深色护眼 (dark)",
            value="dark",
            variable=self.theme_var,
            style="Surface.TRadiobutton",
            command=lambda: self.apply_theme("dark"),
        ).pack(side="left")

        ttk.Checkbutton(
            ui_card,
            text="窗口始终置顶",
            variable=self.always_on_top_var,
            style="Surface.TCheckbutton",
            command=self._apply_always_on_top,
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=2)

        ttk.Checkbutton(
            ui_card,
            text="日志自动滚动到底部",
            variable=self.auto_scroll_log_var,
            style="Surface.TCheckbutton",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=2)

        ttk.Checkbutton(
            ui_card,
            text="启动时自动刷新活跃会话",
            variable=self.auto_refresh_sessions_var,
            style="Surface.TCheckbutton",
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=2)

        ttk.Checkbutton(
            ui_card,
            text="释放会话前二次确认",
            variable=self.confirm_before_stop_session_var,
            style="Surface.TCheckbutton",
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(2, 6))

        ttk.Label(ui_card, text="日志字体大小:", style="Surface.TLabel").grid(
            row=5, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        ttk.Spinbox(
            ui_card,
            from_=8,
            to=20,
            textvariable=self.log_font_size_var,
            width=10,
        ).grid(row=5, column=1, sticky="w", pady=3)

        ttk.Label(ui_card, text="日志最大保留行数:", style="Surface.TLabel").grid(
            row=6, column=0, sticky="w", pady=3, padx=(0, 10)
        )
        ttk.Spinbox(
            ui_card,
            from_=100,
            to=20000,
            increment=100,
            textvariable=self.max_log_lines_var,
            width=10,
        ).grid(row=6, column=1, sticky="w", pady=3)

    def _build_action_bar(self) -> None:
        bar = ttk.Frame(self.left_pane, style="Surface.TFrame", padding=(10, 8))
        bar.grid(row=2, column=0, sticky="ew")

        self.start_stop_btn = ttk.Button(
            bar,
            text="▶ 开始抢卡",
            style="Accent.TButton",
            command=self.toggle_grabbing,
            width=12,
        )
        self.start_stop_btn.pack(side="left", padx=(0, 6))

        self.dry_run_btn = ttk.Button(
            bar,
            text="Dry-Run 试运行",
            style="Small.TButton",
            command=lambda: self.start_grabbing(dry_run=True),
        )
        self.dry_run_btn.pack(side="left", padx=(0, 6))

        ttk.Button(
            bar,
            text="保存配置",
            style="Small.TButton",
            command=self.save_current_config,
        ).pack(side="right")

        ttk.Button(
            bar,
            text="测试通知",
            style="Small.TButton",
            command=self.test_notifications,
        ).pack(side="right", padx=(0, 6))

    def _build_right_panel(self) -> None:
        self.right_pane.columnconfigure(0, weight=1)
        self.right_pane.rowconfigure(0, weight=1)

        self.right_paned = ttk.PanedWindow(self.right_pane, orient=tk.VERTICAL)
        self.right_paned.grid(row=0, column=0, sticky="nsew")

        self._build_sessions_panel()
        self._build_log_panel()

    def _build_sessions_panel(self) -> None:
        panel = ttk.Frame(
            self.right_paned, style="Card.TFrame", padding=(10, 8), height=330
        )
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(1, weight=1)
        self.right_paned.add(panel, weight=1)

        # Header: title on left, global account/environment buttons on right
        header = ttk.Frame(panel, style="Surface.TFrame")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(header, text="活跃会话", style="CardTitle.TLabel").pack(
            side="left"
        )

        hdr_tools = ttk.Frame(header, style="Surface.TFrame")
        hdr_tools.pack(side="right")
        ttk.Button(
            hdr_tools,
            text="刷新",
            style="Compact.TButton",
            command=self.refresh_sessions,
        ).pack(side="left", padx=(0, 3))
        ttk.Button(
            hdr_tools,
            text="查配额",
            style="Compact.TButton",
            command=self.refresh_usage,
        ).pack(side="left", padx=(0, 3))
        ttk.Button(
            hdr_tools,
            text="新建 CPU",
            style="Compact.TButton",
            command=self.create_cpu_session_action,
        ).pack(side="left", padx=(0, 3))
        ttk.Button(
            hdr_tools,
            text="OAuth 登录",
            style="Compact.TButton",
            command=self.launch_oauth_login,
        ).pack(side="left", padx=(0, 3))
        ttk.Button(
            hdr_tools,
            text="SSH 密钥",
            style="Compact.TButton",
            command=self.setup_ssh_key_action,
        ).pack(side="left")

        # Main sessions table (strictly 4 columns, priority vertical expansion)
        tree_wrap = ttk.Frame(panel, style="Surface.TFrame")
        tree_wrap.grid(row=1, column=0, sticky="nsew", pady=(0, 5))
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)

        self.sessions_tree = ttk.Treeview(
            tree_wrap,
            columns=("name", "hardware", "shape", "endpoint"),
            show="headings",
            selectmode="browse",
        )
        self.sessions_tree.heading("name", text="会话名", anchor="w")
        self.sessions_tree.heading("hardware", text="型号", anchor="center")
        self.sessions_tree.heading("shape", text="规格", anchor="w")
        self.sessions_tree.heading("endpoint", text="Endpoint", anchor="w")

        self.sessions_tree.column("name", width=110, minwidth=75, stretch=True)
        self.sessions_tree.column(
            "hardware", width=58, minwidth=50, anchor="center", stretch=False
        )
        self.sessions_tree.column("shape", width=78, minwidth=60, stretch=False)
        self.sessions_tree.column("endpoint", width=145, minwidth=90, stretch=True)

        tree_scroll = ttk.Scrollbar(
            tree_wrap, orient="vertical", command=self.sessions_tree.yview
        )
        self.sessions_tree.configure(yscrollcommand=tree_scroll.set)
        self.sessions_tree.grid(row=0, column=0, sticky="nsew")
        tree_scroll.grid(row=0, column=1, sticky="ns")
        self.sessions_tree.bind("<Double-1>", lambda _e: self.open_selected_session())
        self.sessions_tree.bind(
            "<<TreeviewSelect>>", self._on_session_selection_changed
        )

        # Selected session context bar + embedded Notebook Live Status strip
        sel_bar = ttk.Frame(panel, style="SurfaceAlt.TFrame", padding=(8, 4))
        sel_bar.grid(row=2, column=0, sticky="ew", pady=(0, 5))

        sel_top = ttk.Frame(sel_bar, style="SurfaceAlt.TFrame")
        sel_top.pack(fill="x")
        ttk.Label(
            sel_top,
            textvariable=self.selected_session_var,
            style="SurfaceAltMuted.TLabel",
            wraplength=310,
            justify="left",
        ).pack(side="left", fill="x", expand=True)
        self.nb_status_badge_lbl = tk.Label(
            sel_top,
            textvariable=self.nb_status_badge_var,
            bg="#475569",
            fg="#ffffff",
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=8,
            pady=1,
        )
        self.nb_status_badge_lbl.pack(side="right", padx=(6, 0))

        sel_nb = ttk.Frame(sel_bar, style="SurfaceAlt.TFrame")
        sel_nb.pack(fill="x", pady=(3, 0))
        ttk.Label(
            sel_nb,
            textvariable=self.nb_status_detail_var,
            style="SurfaceAltMuted.TLabel",
            wraplength=180,
            justify="left",
        ).pack(side="left", fill="x", expand=True)
        ttk.Button(
            sel_nb,
            text="📋 笔记控制台",
            style="Compact.TButton",
            command=self.open_selected_kernel_debug_window,
        ).pack(side="right", padx=(3, 0))
        ttk.Button(
            sel_nb,
            text="🔄 查状态",
            style="Compact.TButton",
            command=self.probe_selected_notebook_state_action,
        ).pack(side="right", padx=(3, 0))
        self.copy_nb_api_btn = ttk.Button(
            sel_nb,
            text="📋 复制 API",
            style="Compact.TButton",
            command=self.copy_selected_notebook_api_url,
            state="disabled",
        )
        self.copy_nb_api_btn.pack(side="right")

        # Semantic action row 1: Connect & Run
        tb_conn = ttk.Frame(panel, style="Surface.TFrame")
        tb_conn.grid(row=3, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(tb_conn, text="连接与运行:", style="Muted.TLabel").pack(
            side="left", padx=(0, 5)
        )
        ttk.Button(
            tb_conn,
            text="🌐 网页打开",
            style="Compact.TButton",
            command=self.open_selected_session,
        ).pack(side="left", padx=(0, 3))
        ttk.Button(
            tb_conn,
            text="查看笔记运行情况",
            style="Compact.TButton",
            command=self.view_selected_notebook_status_action,
        ).pack(side="left", padx=(0, 3))
        ttk.Button(
            tb_conn,
            text="复制链接",
            style="Compact.TButton",
            command=self.copy_selected_session_url,
        ).pack(side="left", padx=(0, 3))
        ttk.Button(
            tb_conn,
            text="SSH 终端",
            style="Compact.TButton",
            command=self.launch_ssh_terminal,
        ).pack(side="left", padx=(0, 3))
        ttk.Button(
            tb_conn,
            text="释放会话",
            style="Compact.TButton",
            command=self.stop_selected_session,
        ).pack(side="left")

        # Semantic action row 2: Ops & Guard
        tb_ops = ttk.Frame(panel, style="Surface.TFrame")
        tb_ops.grid(row=4, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(tb_ops, text="运维与监护:", style="Muted.TLabel").pack(
            side="left", padx=(0, 5)
        )
        ttk.Button(
            tb_ops,
            text="健康探针",
            style="Compact.TButton",
            command=self.probe_selected_session,
        ).pack(side="left", padx=(0, 3))
        ttk.Button(
            tb_ops,
            text="GPU 遥测",
            style="Compact.TButton",
            command=self.query_selected_telemetry,
        ).pack(side="left", padx=(0, 3))
        self.keep_alive_btn = ttk.Button(
            tb_ops,
            text="保活心跳",
            style="Compact.TButton",
            command=self.toggle_keep_alive_for_selected,
        )
        self.keep_alive_btn.pack(side="left", padx=(0, 3))
        self.idle_guard_btn = ttk.Button(
            tb_ops,
            text="防空烧",
            style="Compact.TButton",
            command=self.toggle_idle_guard_for_selected,
        )
        self.idle_guard_btn.pack(side="left", padx=(0, 3))
        ttk.Button(
            tb_ops,
            text="重启内核",
            style="Compact.TButton",
            command=self.restart_selected_kernel,
        ).pack(side="left")

        # Semantic action row 3: Workspace & Dev
        tb_dev = ttk.Frame(panel, style="Surface.TFrame")
        tb_dev.grid(row=5, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(tb_dev, text="工作区与开发:", style="Muted.TLabel").pack(
            side="left", padx=(0, 5)
        )
        ttk.Button(
            tb_dev,
            text="文件传输",
            style="Compact.TButton",
            command=self.open_file_manager_dialog,
        ).pack(side="left", padx=(0, 3))
        ttk.Button(
            tb_dev,
            text="VS Code SSH",
            style="Compact.TButton",
            command=self.open_vscode_ssh_dialog,
        ).pack(side="left", padx=(0, 3))
        ttk.Button(
            tb_dev,
            text="导出历史",
            style="Compact.TButton",
            command=self.export_selected_session_log_action,
        ).pack(side="left")

        # Bottom compact status bars
        usage_bar = ttk.Frame(panel, style="SurfaceAlt.TFrame", padding=(8, 3))
        usage_bar.grid(row=6, column=0, sticky="ew", pady=(0, 3))
        ttk.Label(
            usage_bar,
            textvariable=self.usage_var,
            style="SurfaceAltMuted.TLabel",
            wraplength=410,
            justify="left",
        ).pack(side="left", fill="x", expand=True)

        guard_bar = ttk.Frame(panel, style="SurfaceAlt.TFrame", padding=(8, 3))
        guard_bar.grid(row=7, column=0, sticky="ew", pady=(0, 3))
        ttk.Label(
            guard_bar,
            textvariable=self.guard_status_var,
            style="SurfaceAltMuted.TLabel",
            wraplength=410,
            justify="left",
        ).pack(side="left", fill="x", expand=True)

        monitor_bar = ttk.Frame(panel, style="SurfaceAlt.TFrame", padding=(8, 3))
        monitor_bar.grid(row=8, column=0, sticky="ew")
        ttk.Label(
            monitor_bar,
            textvariable=self.monitor_status_var,
            style="SurfaceAltMuted.TLabel",
            wraplength=410,
            justify="left",
        ).pack(side="left", fill="x", expand=True)

    def _build_log_panel(self) -> None:
        panel = ttk.Frame(
            self.right_paned, style="Card.TFrame", padding=(10, 8), height=400
        )
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(1, weight=1)
        self.right_paned.add(panel, weight=2)

        toolbar = ttk.Frame(panel, style="Surface.TFrame")
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 6))

        ttk.Label(toolbar, text="实时日志", style="CardTitle.TLabel").pack(
            side="left"
        )
        ttk.Label(
            toolbar, textvariable=self.log_count_var, style="Muted.TLabel"
        ).pack(side="left", padx=(8, 8))

        self.log_filter_combo = ttk.Combobox(
            toolbar,
            textvariable=self.log_filter_var,
            values=list(LOG_FILTER_OPTIONS),
            state="readonly",
            width=12,
        )
        self.log_filter_combo.pack(side="left")

        ttk.Button(
            toolbar,
            text="导出日志...",
            style="Compact.TButton",
            command=self.export_logs_dialog,
        ).pack(side="right")
        ttk.Button(
            toolbar,
            text="清空日志",
            style="Compact.TButton",
            command=self.clear_logs,
        ).pack(side="right", padx=(0, 4))

        log_wrap = ttk.Frame(panel, style="Surface.TFrame")
        log_wrap.grid(row=1, column=0, sticky="nsew")
        log_wrap.columnconfigure(0, weight=1)
        log_wrap.rowconfigure(0, weight=1)

        self.log_text = tk.Text(
            log_wrap,
            state="disabled",
            wrap="word",
            undo=False,
            width=40,
            height=12,
            font=(MONO_FONT_FAMILY, self.config.log_font_size),
            relief="solid",
            bd=1,
            padx=8,
            pady=6,
            highlightthickness=0,
        )
        log_scroll = ttk.Scrollbar(
            log_wrap, orient="vertical", command=self.log_text.yview
        )
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_scroll.grid(row=0, column=1, sticky="ns")

    def _bind_traces(self) -> None:
        preview_vars: list[tk.Variable] = [
            *self.accel_vars.values(),
            self.skip_occupied_var,
            self.high_mem_var,
            self.reuse_existing_var,
            self.reconcile_retryable_var,
            self.reconcile_delay_var,
            self.allow_cpu_fallback_var,
            self.warn_high_burn_rate_var,
            self.low_ccu_warn_var,
            self.target_count_var,
            self.session_prefix_var,
            self.enable_windows_var,
            self.windows_spec_var,
            self.interval_var,
            self.poll_jitter_var,
            self.assign_retries_var,
            self.open_browser_var,
            self.copy_url_var,
            self.desktop_notify_var,
            self.popup_alert_var,
            self.sound_var,
            self.sound_mode_label_var,
            self.voice_notify_var,
            self.voice_text_template_var,
            self.enable_webhook_var,
            self.webhook_provider_label_var,
            self.webhook_url_var,
            self.telegram_chat_id_var,
            self.enable_notify_cmd_var,
            self.notify_cmd_var,
            self.notify_title_template_var,
            self.notebook_url_var,
            self.bind_notebook_session_var,
            self.colab_authuser_var,
            self.auto_run_notebook_var,
            self.auto_run_mode_label_var,
            self.auto_run_cell_scope_var,
            self.auto_run_cells_var,
            self.auto_run_notebook_path_var,
            self.auto_run_timeout_var,
            self.auto_run_continue_on_error_var,
            self.auto_run_debug_window_var,
            self.anti_flag_guard_var,
            self.inter_gpu_delay_var,
            self.adaptive_backoff_var,
            self.max_backoff_var,
            self.gpu_cooldown_var,
            self.max_attempts_per_hour_var,
            self.post_grab_mount_drive_var,
            self.drive_mount_path_var,
            self.post_grab_install_packages_var,
            self.post_grab_exec_script_var,
            self.post_grab_exec_timeout_var,
            self.verify_stop_on_server_var,
            self.allow_orphan_unassign_var,
            self.enable_keep_alive_var,
            self.keep_alive_interval_min_var,
            self.auto_regrab_on_disconnect_var,
            self.enable_idle_guard_var,
            self.idle_poll_interval_sec_var,
            self.idle_gpu_util_pct_var,
            self.idle_power_watts_var,
            self.idle_alert_minutes_var,
            self.idle_stop_minutes_var,
            self.idle_auto_stop_var,
            self.retry_backoff_var,
            self.request_timeout_var,
            self.subprocess_timeout_var,
            self.auth_mode_label_var,
            self.cli_config_path_var,
            self.colab_bin_var,
        ]
        for var in preview_vars:
            tid = var.trace_add("write", self._on_ui_var_changed)
            self._var_traces.append((var, tid))

        self._var_traces.append(
            (
                self.log_font_size_var,
                self.log_font_size_var.trace_add("write", self._on_log_font_var_changed),
            )
        )
        self._var_traces.append(
            (
                self.max_log_lines_var,
                self.max_log_lines_var.trace_add("write", self._on_max_log_lines_changed),
            )
        )
        self._var_traces.append(
            (
                self.log_filter_var,
                self.log_filter_var.trace_add("write", self._on_log_filter_var_changed),
            )
        )
        scope_tid = self.auto_run_cell_scope_var.trace_add(
            "write", self._on_auto_run_cell_scope_changed
        )
        self._var_traces.append((self.auto_run_cell_scope_var, scope_tid))

    def _refresh_rhythm_estimate(self) -> None:
        enabled = bool(self.anti_flag_guard_var.get())
        interval = _parse_float_or_invalid(self.interval_var.get(), 30.0)
        delay = _parse_float_or_invalid(self.inter_gpu_delay_var.get(), 2.5)
        max_hr = _parse_int_or_invalid(self.max_attempts_per_hour_var.get(), 60)
        selected_count = max(1, sum(1 for v in self.accel_vars.values() if v.get()))
        round_sec = max(1.0, max(0.5, interval) + max(0, selected_count - 1) * max(0.0, delay))
        est_rate = max(1, int(round(3600.0 * selected_count / round_sec)))
        if enabled:
            if max_hr > 0:
                capped = min(max_hr, est_rate)
                self.rhythm_estimate_var.set(
                    f"预计高频阈值: ≤ {max_hr} 次/小时（当前约 {capped} 次/小时 · 防风控守护已启用）"
                )
            else:
                self.rhythm_estimate_var.set(
                    f"预计高频阈值: 不限小时次数（当前约 {est_rate} 次/小时 · 防风控守护已启用）"
                )
        else:
            self.rhythm_estimate_var.set(
                f"预计高频阈值: 未限流（当前约 {est_rate} 次/小时 · 标准快速模式）"
            )

    def _refresh_guard_status_idle(self) -> None:
        if self._is_grabbing:
            return
        max_hr = _parse_int_or_invalid(self.max_attempts_per_hour_var.get(), 60)
        if max_hr < 0:
            max_hr = 60
        self.guard_status_var.set(
            _format_guard_status_text(
                {
                    "enabled": bool(self.anti_flag_guard_var.get()),
                    "attempts_last_hour": 0,
                    "max_attempts_per_hour": max_hr,
                    "cooldowns": {},
                    "consecutive_failed_rounds": 0,
                    "backoff_remaining_sec": 0.0,
                }
            )
        )

    def _cancel_cli_preview_refresh(self) -> None:
        aid = self._preview_after_id
        if aid is not None:
            self._preview_after_id = None
            self._after_ids.discard(aid)
            try:
                self.root.after_cancel(aid)
            except tk.TclError:
                pass

    def _sync_auto_run_cell_scope_ui(self) -> None:
        scope_key = self._label_to_key(
            self.auto_run_cell_scope_var.get(),
            cfg_mod.AUTO_RUN_CELL_SCOPE_LABELS,
            "all",
        )
        try:
            self.auto_run_cells_entry.configure(
                state="normal" if scope_key == "selected" else "disabled"
            )
        except tk.TclError:
            pass

    def _on_auto_run_cell_scope_changed(self, *_args: object) -> None:
        if self._closing:
            return
        self._sync_auto_run_cell_scope_ui()

    def _schedule_cli_preview_refresh(self) -> None:
        if self._closing:
            return
        self._cancel_cli_preview_refresh()

        def _run_debounced() -> None:
            self._preview_after_id = None
            if self._closing:
                return
            self._refresh_rhythm_estimate()
            self._refresh_guard_status_idle()
            self._refresh_cli_preview()

        self._preview_after_id = self._schedule_after(80, _run_debounced)

    def _on_ui_var_changed(self, *_args: object) -> None:
        if self._suppress_ui_traces or self._closing:
            return
        self._refresh_order_preview()
        if not self._is_grabbing:
            parsed_target = _parse_int_or_invalid(self.target_count_var.get(), 0)
            if parsed_target >= 1:
                self._target_count = parsed_target
                self._refresh_stats_label()
        self._schedule_cli_preview_refresh()

    def _on_log_font_var_changed(self, *_args: object) -> None:
        if self._suppress_ui_traces or self._closing:
            return
        self._apply_log_font_size()

    def _on_max_log_lines_changed(self, *_args: object) -> None:
        if self._suppress_ui_traces or self._closing:
            return
        self._trim_log_lines()

    def _on_log_filter_var_changed(self, *_args: object) -> None:
        if self._suppress_ui_traces or self._closing:
            return
        self._rebuild_log_view()

    # ------------------------------------------------------------------
    # Accelerators, priority listbox, presets
    # ------------------------------------------------------------------

    def _on_accel_checkbox_changed(self, _name: str) -> None:
        self._refresh_priority_listbox()
        self._refresh_order_preview()
        self._refresh_cli_preview()

    def _on_priority_double_click(self, _event: tk.Event[Any]) -> None:
        sel = self.priority_listbox.curselection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self.available_order):
            self.toggle_accelerator(self.available_order[idx])
            self.priority_listbox.selection_clear(0, tk.END)
            self.priority_listbox.selection_set(idx)
            self.priority_listbox.activate(idx)

    def _refresh_priority_listbox(self, select_index: int | None = None) -> None:
        prev_sel = self.priority_listbox.curselection()
        keep_idx = select_index
        if keep_idx is None and prev_sel:
            keep_idx = int(prev_sel[0])

        self.priority_listbox.delete(0, tk.END)
        for name in self.available_order:
            mark = "✓" if self.accel_vars[name].get() else " "
            kind = _accel_kind(name)
            self.priority_listbox.insert(tk.END, f"[{mark}] {name} ({kind})")

        if keep_idx is not None and 0 <= keep_idx < len(self.available_order):
            self.priority_listbox.selection_set(keep_idx)
            self.priority_listbox.activate(keep_idx)
            self.priority_listbox.see(keep_idx)

    def _refresh_order_preview(self) -> None:
        selected = [
            name for name in self.available_order if self.accel_vars[name].get()
        ]
        if selected:
            self.order_preview_var.set("当前申请顺序：" + " → ".join(selected))
        else:
            self.order_preview_var.set("当前申请顺序：（未选择，请至少勾选 1 种加速器）")

    def toggle_accelerator(self, name: str, selected: bool | None = None) -> bool:
        """Toggle or explicitly set whether `name` is selected."""
        normalized = name.strip().upper()
        if normalized not in self.accel_vars:
            raise ValueError(f"Unsupported accelerator: {name!r}")
        new_val = (
            (not self.accel_vars[normalized].get())
            if selected is None
            else bool(selected)
        )
        self.accel_vars[normalized].set(new_val)
        self._refresh_priority_listbox()
        self._refresh_order_preview()
        self._refresh_cli_preview()
        return new_val

    def move_accelerator_up(self, index: int | None = None) -> bool:
        """Move the selected (or indexed) accelerator up one priority slot."""
        idx = index
        if idx is None:
            sel = self.priority_listbox.curselection()
            if not sel:
                return False
            idx = int(sel[0])
        if idx <= 0 or idx >= len(self.available_order):
            return False

        self.available_order[idx - 1], self.available_order[idx] = (
            self.available_order[idx],
            self.available_order[idx - 1],
        )
        self._refresh_priority_listbox(select_index=idx - 1)
        self._refresh_order_preview()
        self._refresh_cli_preview()
        return True

    def move_accelerator_down(self, index: int | None = None) -> bool:
        """Move the selected (or indexed) accelerator down one priority slot."""
        idx = index
        if idx is None:
            sel = self.priority_listbox.curselection()
            if not sel:
                return False
            idx = int(sel[0])
        if idx < 0 or idx >= len(self.available_order) - 1:
            return False

        self.available_order[idx], self.available_order[idx + 1] = (
            self.available_order[idx + 1],
            self.available_order[idx],
        )
        self._refresh_priority_listbox(select_index=idx + 1)
        self._refresh_order_preview()
        self._refresh_cli_preview()
        return True

    def reset_accelerator_order(self) -> None:
        """Restore `available_order` to default order."""
        self.available_order = list(cfg_mod.ALL_ACCELERATORS)
        self._refresh_priority_listbox(select_index=0)
        self._refresh_order_preview()
        self._refresh_cli_preview()

    def _on_preset_selected(self, _event: tk.Event[Any]) -> None:
        preset_name = self.preset_var.get().strip()
        if preset_name:
            self.apply_preset_by_name(preset_name)

    def _on_auth_mode_selected(self, _event: tk.Event[Any] | None = None) -> None:
        if AUTH_LABEL_TO_VALUE.get(self.auth_mode_label_var.get(), "") == "adc":
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] [提示] 已切换认证模式为 adc（Google Cloud ADC）："
                "普通个人账号通常未配置 ADC 凭据，可能导致刷新会话与查询配额报错；"
                "如使用常规 OAuth 登录请改回「默认(空)」或「oauth2」。",
            )

    def apply_preset_by_name(self, preset_name: str) -> None:
        """Apply a built-in preset to the current form while keeping personalization."""
        if preset_name not in cfg_mod.BUILTIN_PRESETS:
            raise KeyError(f"Unknown preset: {preset_name!r}")
        current_cfg = self.build_config_from_ui()
        updated = cfg_mod.apply_preset(current_cfg, preset_name)
        self.apply_config_to_ui(updated)
        self.preset_var.set(preset_name)
        self.append_log(
            "INFO",
            f"[{_format_bjt_clock(self._clock())} BJT] 已应用快捷方案：{preset_name}（如需长期生效请点击“保存配置”）。",
        )

    def apply_anti_flag_profile_by_name(self, profile_name: str) -> None:
        """Apply a built-in anti-flag throttling profile to the current form."""
        if profile_name not in cfg_mod.ANTI_FLAG_PROFILES:
            raise KeyError(f"Unknown anti-flag profile: {profile_name!r}")
        current_cfg = self.build_config_from_ui()
        updated = cfg_mod.apply_anti_flag_profile(current_cfg, profile_name)
        self.apply_config_to_ui(updated)
        self.append_log(
            "INFO",
            f"[{_format_bjt_clock(self._clock())} BJT] 已应用防风控节奏：{profile_name}（如需长期生效请点击“保存配置”）。",
        )

    def _apply_window_preset(self, spec: str) -> None:
        self.windows_spec_var.set(spec)
        self.enable_windows_var.set(True)
        self._refresh_cli_preview()

    # ------------------------------------------------------------------
    # Config serialization & dialogs
    # ------------------------------------------------------------------

    def _label_to_key(
        self, label: str, mapping: dict[str, str], default_key: str
    ) -> str:
        for key, text in mapping.items():
            if text == label:
                return key
        return default_key

    def build_config_from_ui(self) -> cfg_mod.GrabberConfig:
        """Collect current UI values into a normalized `GrabberConfig`."""
        order = list(self.available_order)
        selected = [name for name in order if self.accel_vars[name].get()]

        sound_mode = self._label_to_key(
            self.sound_mode_label_var.get(), cfg_mod.SOUND_MODE_LABELS, "chime"
        )
        webhook_provider = self._label_to_key(
            self.webhook_provider_label_var.get(),
            cfg_mod.WEBHOOK_PROVIDER_LABELS,
            "auto",
        )
        auto_run_mode = self._label_to_key(
            self.auto_run_mode_label_var.get(),
            cfg_mod.AUTO_RUN_MODE_LABELS,
            "kernel",
        )
        auto_run_cell_scope = self._label_to_key(
            self.auto_run_cell_scope_var.get(),
            cfg_mod.AUTO_RUN_CELL_SCOPE_LABELS,
            "all",
        )
        auth_mode = AUTH_LABEL_TO_VALUE.get(self.auth_mode_label_var.get(), "")

        raw_cfg = cfg_mod.GrabberConfig(
            selected_accelerators=selected,
            available_order=order,
            skip_occupied=bool(self.skip_occupied_var.get()),
            high_mem=bool(self.high_mem_var.get()),
            target_count=_parse_int_or_invalid(self.target_count_var.get(), 0),
            session_prefix=self.session_prefix_var.get(),
            enable_windows=bool(self.enable_windows_var.get()),
            windows_spec=self.windows_spec_var.get(),
            interval=_parse_float_or_invalid(self.interval_var.get(), -1.0),
            assign_retries=_parse_int_or_invalid(self.assign_retries_var.get(), -1),
            retry_backoff=_parse_float_or_invalid(self.retry_backoff_var.get(), -1.0),
            request_timeout=self.request_timeout_var.get(),
            subprocess_timeout=_parse_float_or_invalid(
                self.subprocess_timeout_var.get(), -1.0
            ),
            open_browser=bool(self.open_browser_var.get()),
            copy_url=bool(self.copy_url_var.get()),
            notebook_url=self.notebook_url_var.get(),
            saved_notebooks=list(self._saved_notebooks),
            bind_notebook_session=bool(self.bind_notebook_session_var.get()),
            colab_authuser=self.colab_authuser_var.get(),
            desktop_notify=bool(self.desktop_notify_var.get()),
            sound=bool(self.sound_var.get()),
            sound_mode=sound_mode,
            popup_alert=bool(self.popup_alert_var.get()),
            enable_webhook=bool(self.enable_webhook_var.get()),
            webhook_provider=webhook_provider,
            webhook_url=self.webhook_url_var.get(),
            telegram_chat_id=self.telegram_chat_id_var.get(),
            enable_notify_cmd=bool(self.enable_notify_cmd_var.get()),
            notify_cmd=self.notify_cmd_var.get(),
            notify_title_template=self.notify_title_template_var.get(),
            colab_bin=self.colab_bin_var.get(),
            auth_mode=auth_mode,
            config_path=self.cli_config_path_var.get(),
            theme=self.theme_var.get(),
            always_on_top=bool(self.always_on_top_var.get()),
            log_font_size=_parse_int_or_invalid(self.log_font_size_var.get(), 0),
            auto_scroll_log=bool(self.auto_scroll_log_var.get()),
            max_log_lines=_parse_int_or_invalid(self.max_log_lines_var.get(), 0),
            auto_refresh_sessions=bool(self.auto_refresh_sessions_var.get()),
            confirm_before_stop_session=bool(
                self.confirm_before_stop_session_var.get()
            ),
            active_profile_name=self.config.active_profile_name,
            reuse_existing=bool(self.reuse_existing_var.get()),
            reconcile_on_retryable_error=bool(self.reconcile_retryable_var.get()),
            reconcile_delay_sec=_parse_float_or_invalid(
                self.reconcile_delay_var.get(), -1.0
            ),
            poll_jitter_sec=_parse_float_or_invalid(
                self.poll_jitter_var.get(), -1.0
            ),
            allow_cpu_fallback=bool(self.allow_cpu_fallback_var.get()),
            verify_stop_on_server=bool(self.verify_stop_on_server_var.get()),
            allow_orphan_unassign=bool(self.allow_orphan_unassign_var.get()),
            voice_notify=bool(self.voice_notify_var.get()),
            voice_text_template=self.voice_text_template_var.get(),
            warn_high_burn_rate=bool(self.warn_high_burn_rate_var.get()),
            low_ccu_warn_threshold=_parse_float_or_invalid(
                self.low_ccu_warn_var.get(), -1.0
            ),
            enable_keep_alive=bool(self.enable_keep_alive_var.get()),
            keep_alive_interval_min=_parse_float_or_invalid(
                self.keep_alive_interval_min_var.get(), 0.0
            ),
            enable_idle_guard=bool(self.enable_idle_guard_var.get()),
            idle_poll_interval_sec=_parse_float_or_invalid(
                self.idle_poll_interval_sec_var.get(), 0.0
            ),
            idle_gpu_util_pct=_parse_float_or_invalid(
                self.idle_gpu_util_pct_var.get(), -1.0
            ),
            idle_power_watts=_parse_float_or_invalid(
                self.idle_power_watts_var.get(), -1.0
            ),
            idle_alert_minutes=_parse_float_or_invalid(
                self.idle_alert_minutes_var.get(), 0.0
            ),
            idle_stop_minutes=_parse_float_or_invalid(
                self.idle_stop_minutes_var.get(), 0.0
            ),
            idle_auto_stop=bool(self.idle_auto_stop_var.get()),
            post_grab_mount_drive=bool(self.post_grab_mount_drive_var.get()),
            drive_mount_path=self.drive_mount_path_var.get(),
            post_grab_install_packages=self.post_grab_install_packages_var.get(),
            post_grab_exec_script=self.post_grab_exec_script_var.get(),
            post_grab_exec_timeout=_parse_float_or_invalid(
                self.post_grab_exec_timeout_var.get(), -1.0
            ),
            auto_run_notebook=bool(self.auto_run_notebook_var.get()),
            auto_run_mode=auto_run_mode,
            auto_run_notebook_path=self.auto_run_notebook_path_var.get(),
            auto_run_timeout=_parse_float_or_invalid(
                self.auto_run_timeout_var.get(), -1.0
            ),
            auto_run_cell_scope=auto_run_cell_scope,
            auto_run_cells=self.auto_run_cells_var.get(),
            auto_run_continue_on_error=bool(
                self.auto_run_continue_on_error_var.get()
            ),
            auto_run_debug_window=bool(
                self.auto_run_debug_window_var.get()
            ),
            auto_regrab_on_disconnect=bool(
                self.auto_regrab_on_disconnect_var.get()
            ),
            anti_flag_guard=bool(self.anti_flag_guard_var.get()),
            inter_gpu_delay_sec=_parse_float_or_invalid(
                self.inter_gpu_delay_var.get(), -1.0
            ),
            adaptive_backoff=bool(self.adaptive_backoff_var.get()),
            max_backoff_sec=_parse_float_or_invalid(
                self.max_backoff_var.get(), -1.0
            ),
            gpu_cooldown_sec=_parse_float_or_invalid(
                self.gpu_cooldown_var.get(), -1.0
            ),
            max_attempts_per_hour=_parse_int_or_invalid(
                self.max_attempts_per_hour_var.get(), -1
            ),
        )
        return cfg_mod.normalize_config(raw_cfg)

    def apply_config_to_ui(self, cfg: cfg_mod.GrabberConfig) -> None:
        """Populate UI controls from `cfg` and immediately refresh previews/theme."""
        cleaned = cfg_mod.normalize_config(cfg)
        self.config = cleaned
        self._suppress_ui_traces = True
        try:
            self.available_order = list(cleaned.available_order)
            selected_set = set(cleaned.selected_accelerators)
            for name in cfg_mod.ALL_ACCELERATORS:
                self.accel_vars[name].set(name in selected_set)

            self.skip_occupied_var.set(cleaned.skip_occupied)
            self.high_mem_var.set(cleaned.high_mem)
            self.reuse_existing_var.set(cleaned.reuse_existing)
            self.reconcile_retryable_var.set(cleaned.reconcile_on_retryable_error)
            self.reconcile_delay_var.set(f"{cleaned.reconcile_delay_sec:g}")
            self.allow_cpu_fallback_var.set(cleaned.allow_cpu_fallback)
            self.warn_high_burn_rate_var.set(cleaned.warn_high_burn_rate)
            self.low_ccu_warn_var.set(f"{cleaned.low_ccu_warn_threshold:g}")
            self.target_count_var.set(str(cleaned.target_count))
            self.session_prefix_var.set(cleaned.session_prefix)

            self.enable_windows_var.set(cleaned.enable_windows)
            self.windows_spec_var.set(cleaned.windows_spec)
            self.interval_var.set(f"{cleaned.interval:g}")
            self.poll_jitter_var.set(f"{cleaned.poll_jitter_sec:g}")
            self.assign_retries_var.set(str(cleaned.assign_retries))

            self.open_browser_var.set(cleaned.open_browser)
            self.copy_url_var.set(cleaned.copy_url)
            self.desktop_notify_var.set(cleaned.desktop_notify)
            self.popup_alert_var.set(cleaned.popup_alert)
            self.sound_var.set(cleaned.sound)
            self.sound_mode_label_var.set(
                cfg_mod.SOUND_MODE_LABELS.get(
                    cleaned.sound_mode, cfg_mod.SOUND_MODE_LABELS["chime"]
                )
            )
            self.voice_notify_var.set(cleaned.voice_notify)
            self.voice_text_template_var.set(cleaned.voice_text_template)
            self.enable_webhook_var.set(cleaned.enable_webhook)
            self.webhook_provider_label_var.set(
                cfg_mod.WEBHOOK_PROVIDER_LABELS.get(
                    cleaned.webhook_provider, cfg_mod.WEBHOOK_PROVIDER_LABELS["auto"]
                )
            )
            self.webhook_url_var.set(cleaned.webhook_url)
            self.telegram_chat_id_var.set(cleaned.telegram_chat_id)
            self.enable_notify_cmd_var.set(cleaned.enable_notify_cmd)
            self.notify_cmd_var.set(cleaned.notify_cmd)
            self.notify_title_template_var.set(cleaned.notify_title_template)

            self._saved_notebooks = list(cleaned.saved_notebooks)
            self.notebook_combo.configure(values=list(self._saved_notebooks))
            self.notebook_url_var.set(cleaned.notebook_url)
            try:
                self.notebook_combo.set(cleaned.notebook_url)
            except tk.TclError:
                pass
            self.bind_notebook_session_var.set(cleaned.bind_notebook_session)
            self.colab_authuser_var.set(cleaned.colab_authuser)

            self.auto_run_notebook_var.set(cleaned.auto_run_notebook)
            self.auto_run_mode_label_var.set(
                cfg_mod.AUTO_RUN_MODE_LABELS.get(
                    cleaned.auto_run_mode, cfg_mod.AUTO_RUN_MODE_LABELS["kernel"]
                )
            )
            self.auto_run_cell_scope_var.set(
                cfg_mod.AUTO_RUN_CELL_SCOPE_LABELS.get(
                    cleaned.auto_run_cell_scope,
                    cfg_mod.AUTO_RUN_CELL_SCOPE_LABELS["all"],
                )
            )
            self.auto_run_cells_var.set(cleaned.auto_run_cells)
            self._sync_auto_run_cell_scope_ui()
            self.auto_run_notebook_path_var.set(cleaned.auto_run_notebook_path)
            self.auto_run_timeout_var.set(f"{cleaned.auto_run_timeout:g}")
            self.auto_run_continue_on_error_var.set(
                cleaned.auto_run_continue_on_error
            )
            self.auto_run_debug_window_var.set(cleaned.auto_run_debug_window)

            self.anti_flag_guard_var.set(cleaned.anti_flag_guard)
            self.inter_gpu_delay_var.set(f"{cleaned.inter_gpu_delay_sec:g}")
            self.adaptive_backoff_var.set(cleaned.adaptive_backoff)
            self.max_backoff_var.set(f"{cleaned.max_backoff_sec:g}")
            self.gpu_cooldown_var.set(f"{cleaned.gpu_cooldown_sec:g}")
            self.max_attempts_per_hour_var.set(str(cleaned.max_attempts_per_hour))

            self.post_grab_mount_drive_var.set(cleaned.post_grab_mount_drive)
            self.drive_mount_path_var.set(cleaned.drive_mount_path)
            self.post_grab_install_packages_var.set(cleaned.post_grab_install_packages)
            self.post_grab_exec_script_var.set(cleaned.post_grab_exec_script)
            self.post_grab_exec_timeout_var.set(f"{cleaned.post_grab_exec_timeout:g}")

            self.verify_stop_on_server_var.set(cleaned.verify_stop_on_server)
            self.allow_orphan_unassign_var.set(cleaned.allow_orphan_unassign)
            self.enable_keep_alive_var.set(cleaned.enable_keep_alive)
            self.keep_alive_interval_min_var.set(f"{cleaned.keep_alive_interval_min:g}")
            self.auto_regrab_on_disconnect_var.set(
                cleaned.auto_regrab_on_disconnect
            )
            self.enable_idle_guard_var.set(cleaned.enable_idle_guard)
            self.idle_poll_interval_sec_var.set(f"{cleaned.idle_poll_interval_sec:g}")
            self.idle_gpu_util_pct_var.set(f"{cleaned.idle_gpu_util_pct:g}")
            self.idle_power_watts_var.set(f"{cleaned.idle_power_watts:g}")
            self.idle_alert_minutes_var.set(f"{cleaned.idle_alert_minutes:g}")
            self.idle_stop_minutes_var.set(f"{cleaned.idle_stop_minutes:g}")
            self.idle_auto_stop_var.set(cleaned.idle_auto_stop)

            self.retry_backoff_var.set(f"{cleaned.retry_backoff:g}")
            self.request_timeout_var.set(cleaned.request_timeout)
            self.subprocess_timeout_var.set(f"{cleaned.subprocess_timeout:g}")
            self.auth_mode_label_var.set(
                AUTH_VALUE_TO_LABEL.get(cleaned.auth_mode, "默认(空)")
            )
            self.cli_config_path_var.set(cleaned.config_path)
            self.colab_bin_var.set(cleaned.colab_bin)

            theme_name = cleaned.theme if cleaned.theme in THEMES else "light"
            self.theme_var.set(theme_name)
            self.always_on_top_var.set(cleaned.always_on_top)
            self.auto_scroll_log_var.set(cleaned.auto_scroll_log)
            self.auto_refresh_sessions_var.set(cleaned.auto_refresh_sessions)
            self.confirm_before_stop_session_var.set(
                cleaned.confirm_before_stop_session
            )
            self.log_font_size_var.set(str(cleaned.log_font_size))
            self.max_log_lines_var.set(str(cleaned.max_log_lines))
            self.active_profile_var.set(
                _format_active_profile_label(cleaned.active_profile_name)
            )
        finally:
            self._suppress_ui_traces = False

        self._cancel_cli_preview_refresh()
        self._refresh_priority_listbox()
        self._refresh_order_preview()
        self._refresh_rhythm_estimate()
        self._refresh_guard_status_idle()
        self._update_webhook_hint()
        self.apply_theme(self.theme_var.get())
        self._apply_always_on_top()
        self._apply_log_font_size()
        self._trim_log_lines()
        if not self._is_grabbing:
            self._target_count = cleaned.target_count
            self._refresh_stats_label()
        self._refresh_cli_preview()

    def _validate_and_report(self, cfg: cfg_mod.GrabberConfig) -> bool:
        errors = cfg_mod.validate_config(cfg)
        if not errors:
            return True
        for err in errors:
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] 配置校验失败：{err}",
            )
        return False

    def save_current_config(self) -> bool:
        """Validate UI settings and save them to `self.config_path`."""
        cfg = self.build_config_from_ui()
        if not self._validate_and_report(cfg):
            return False
        try:
            cfg_mod.save_config(cfg, self.config_path)
        except OSError as exc:
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] 保存配置失败：{exc}",
            )
            return False
        self.config = cfg
        self.append_log(
            "SUCCESS",
            f"[{_format_bjt_clock(self._clock())} BJT] 配置已保存至 {self.config_path}",
        )
        return True

    def import_config_dialog(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title="导入配置 JSON",
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return
        loaded = cfg_mod.load_config(path)
        self.apply_config_to_ui(loaded)
        self.append_log(
            "INFO",
            f"[{_format_bjt_clock(self._clock())} BJT] 已从 {path} 导入配置（请按需点击“保存配置”）。",
        )

    def export_config_dialog(self) -> None:
        cfg = self.build_config_from_ui()
        if not self._validate_and_report(cfg):
            return
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title="导出配置 JSON",
            defaultextension=".json",
            initialfile="colab_auto_config.json",
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            cfg_mod.save_config(cfg, path)
        except OSError as exc:
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] 导出配置失败：{exc}",
            )
            return
        self.append_log(
            "SUCCESS",
            f"[{_format_bjt_clock(self._clock())} BJT] 配置已导出至 {path}",
        )

    def reset_to_defaults(self) -> None:
        if self.show_popups:
            confirmed = messagebox.askyesno(
                "恢复默认设置",
                "确定将当前表单恢复为出厂默认配置吗？（需点击“保存配置”才会覆盖配置文件）",
                parent=self.root,
            )
            if not confirmed:
                return
        self.apply_config_to_ui(cfg_mod.GrabberConfig())
        self.preset_var.set("")
        self.append_log(
            "INFO",
            f"[{_format_bjt_clock(self._clock())} BJT] 已恢复默认设置。",
        )

    def refresh_profiles_list(self) -> list[str]:
        """Refresh the saved named profiles dropdown and return sorted names."""
        try:
            names = cfg_mod.list_saved_profiles(self.profiles_dir)
        except OSError:
            names = []
        try:
            self.profile_combo.configure(values=names)
        except tk.TclError:
            pass
        current_sel = self.selected_profile_var.get().strip()
        if current_sel not in names:
            if self.config.active_profile_name in names:
                self.selected_profile_var.set(self.config.active_profile_name)
            elif names:
                self.selected_profile_var.set(names[0])
            else:
                self.selected_profile_var.set("")
        return names

    def save_config_as_name(self, name: str, *, overwrite: bool = True) -> bool:
        """Validate UI configuration and save it as a named profile under `self.profiles_dir`."""
        cfg = self.build_config_from_ui()
        if not self._validate_and_report(cfg):
            return False
        try:
            saved_path = cfg_mod.save_named_profile(
                cfg,
                name,
                profiles_dir=self.profiles_dir,
                overwrite=overwrite,
            )
        except (ValueError, FileExistsError, OSError) as exc:
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] 保存命名配置失败：{exc}",
            )
            return False

        clean_name = (
            saved_path.stem
            if isinstance(saved_path, Path)
            else str(name).strip()
        )
        self.config = replace(cfg, active_profile_name=clean_name)
        self.refresh_profiles_list()
        self.selected_profile_var.set(clean_name)
        self.active_profile_var.set(_format_active_profile_label(clean_name))
        self.append_log(
            "SUCCESS",
            f"[{_format_bjt_clock(self._clock())} BJT] 已将当前配置另存为方案 '{clean_name}'。",
        )
        return True

    def save_config_as_new_name_dialog(self) -> None:
        """Prompt for a profile name and save the current UI config."""
        initial = (
            self.config.active_profile_name
            or self.selected_profile_var.get().strip()
        )
        name = simpledialog.askstring(
            "配置另存为新名称",
            "请输入新配置方案名称：",
            initialvalue=initial,
            parent=self.root,
        )
        if name is None:
            return
        clean = name.strip()
        if not clean:
            self.save_config_as_name(name)
            return
        try:
            existing = set(cfg_mod.list_saved_profiles(self.profiles_dir))
        except OSError:
            existing = set()
        if clean in existing and self.show_popups:
            confirmed = messagebox.askyesno(
                "覆盖已有配置",
                f"配置方案 '{clean}' 已存在，是否覆盖？",
                parent=self.root,
            )
            if not confirmed:
                return
        self.save_config_as_name(clean, overwrite=True)

    def load_profile_by_name(self, name: str) -> bool:
        """Load a named profile from `self.profiles_dir` and apply it to UI."""
        clean_target = name.strip() if isinstance(name, str) else ""
        if not clean_target:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先选择要加载的命名配置方案。",
            )
            return False
        try:
            loaded = cfg_mod.load_named_profile(
                clean_target, profiles_dir=self.profiles_dir
            )
        except (ValueError, FileNotFoundError, OSError) as exc:
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] 加载命名配置 '{clean_target}' 失败：{exc}",
            )
            return False

        self.apply_config_to_ui(loaded)
        self.refresh_profiles_list()
        resolved_name = loaded.active_profile_name or clean_target
        self.selected_profile_var.set(resolved_name)
        self.active_profile_var.set(_format_active_profile_label(resolved_name))
        self.append_log(
            "INFO",
            f"[{_format_bjt_clock(self._clock())} BJT] 已加载命名配置方案 '{resolved_name}'。",
        )
        return True

    def load_selected_profile(self) -> bool:
        """Load the profile currently selected in `self.profile_combo`."""
        return self.load_profile_by_name(self.selected_profile_var.get())

    def rename_profile(self, old_name: str, new_name: str) -> bool:
        """Rename a saved named profile and sync active status."""
        old_clean = old_name.strip() if isinstance(old_name, str) else ""
        if not old_clean:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先选择要重命名的配置方案。",
            )
            return False
        try:
            saved_path = cfg_mod.rename_named_profile(
                old_clean, new_name, profiles_dir=self.profiles_dir
            )
        except (ValueError, FileNotFoundError, FileExistsError, OSError) as exc:
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] 重命名配置 '{old_clean}' 失败：{exc}",
            )
            return False

        new_clean = (
            saved_path.stem
            if isinstance(saved_path, Path)
            else str(new_name).strip()
        )
        if self.config.active_profile_name == old_clean:
            self.config = replace(self.config, active_profile_name=new_clean)
            self.active_profile_var.set(_format_active_profile_label(new_clean))
        self.refresh_profiles_list()
        self.selected_profile_var.set(new_clean)
        self.append_log(
            "SUCCESS",
            f"[{_format_bjt_clock(self._clock())} BJT] 已将配置方案 '{old_clean}' 重命名为 '{new_clean}'。",
        )
        return True

    def rename_selected_profile_dialog(self) -> None:
        """Prompt for a new name and rename the selected profile."""
        old_name = self.selected_profile_var.get().strip()
        if not old_name:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先选择要重命名的配置方案。",
            )
            return
        new_name = simpledialog.askstring(
            "重命名配置方案",
            f"将配置 '{old_name}' 重命名为：",
            initialvalue=old_name,
            parent=self.root,
        )
        if new_name is None:
            return
        self.rename_profile(old_name, new_name)

    def delete_profile_by_name(self, name: str) -> bool:
        """Delete a named profile from `self.profiles_dir`."""
        clean = name.strip() if isinstance(name, str) else ""
        if not clean:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先选择要删除的配置方案。",
            )
            return False
        try:
            deleted = cfg_mod.delete_named_profile(
                clean, profiles_dir=self.profiles_dir
            )
        except (ValueError, OSError) as exc:
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] 删除配置 '{clean}' 失败：{exc}",
            )
            return False

        if not deleted:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 未找到配置方案 '{clean}'。",
            )
            self.refresh_profiles_list()
            return False

        if self.config.active_profile_name == clean:
            self.config = replace(self.config, active_profile_name="")
            self.active_profile_var.set(_format_active_profile_label(""))
        self.refresh_profiles_list()
        self.append_log(
            "INFO",
            f"[{_format_bjt_clock(self._clock())} BJT] 已删除配置方案 '{clean}'。",
        )
        return True

    def delete_selected_profile(self) -> bool:
        """Delete the currently selected profile after optional confirmation."""
        name = self.selected_profile_var.get().strip()
        if not name:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先选择要删除的配置方案。",
            )
            return False
        if self.show_popups:
            confirmed = messagebox.askyesno(
                "确认删除配置",
                f"确定删除配置方案 '{name}' 吗？删除后不可恢复。",
                parent=self.root,
            )
            if not confirmed:
                return False
        return self.delete_profile_by_name(name)

    def _refresh_cli_preview(self) -> None:
        try:
            cfg = self.build_config_from_ui()
            preview = cfg_mod.format_cli_preview(cfg)
        except Exception:
            preview = ".\\start.cmd"

        try:
            self.cli_preview_text.configure(state="normal")
            self.cli_preview_text.delete("1.0", tk.END)
            self.cli_preview_text.insert("1.0", preview)
            self.cli_preview_text.configure(state="disabled")
        except tk.TclError:
            pass

    def copy_cli_preview(self) -> bool:
        text = self.cli_preview_text.get("1.0", tk.END).strip()
        if not text:
            return False
        ok = self.copy_text_to_clipboard(text)
        if ok:
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 已复制等效 CLI 命令到剪贴板。",
            )
        return ok

    def _persist_config_fields(self, **updates: Any) -> bool:
        """Atomically persist targeted config fields to `self.config_path` and sync `self.config`."""
        base_cfg = (
            cfg_mod.load_config(self.config_path)
            if self.config_path.is_file()
            else self.config
        )
        persisted = cfg_mod.normalize_config(replace(base_cfg, **updates))
        try:
            cfg_mod.save_config(persisted, self.config_path)
        except OSError as exc:
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] 自动保存配置失败：{exc}",
            )
            return False
        self.config = cfg_mod.normalize_config(replace(self.config, **updates))
        return True

    def add_current_notebook(self) -> bool:
        url = self.notebook_url_var.get().strip()
        if not url:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先输入目标笔记本 URL 再加入常用。",
            )
            return False
        if not cfg_mod._is_valid_http_url(url):
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] Notebook URL 必须以 http:// 或 https:// 开头并包含有效域名（且不含空白字符）。",
            )
            return False
        existed = url in self._saved_notebooks
        if not existed:
            self._saved_notebooks.append(url)
            self.notebook_combo.configure(values=list(self._saved_notebooks))
        self.notebook_url_var.set(url)
        try:
            self.notebook_combo.set(url)
        except tk.TclError:
            pass
        saved_ok = self._persist_config_fields(
            notebook_url=url,
            saved_notebooks=list(self._saved_notebooks),
        )
        self._refresh_cli_preview()
        suffix = "，并已保存配置" if saved_ok else ""
        if existed:
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 该链接已在常用笔记本列表中{suffix}：{url}",
            )
        else:
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 已加入常用笔记本列表{suffix}：{url}",
            )
        return saved_ok

    def remove_current_notebook_history(self) -> bool:
        """Remove only the current notebook URL from saved history, clear input, and persist."""
        url = self.notebook_url_var.get().strip()
        if not url:
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 当前目标笔记本 URL 为空；如需删除全部历史记录请点击「清空」。",
            )
            return False
        removed = False
        if url in self._saved_notebooks:
            self._saved_notebooks = [
                item for item in self._saved_notebooks if item != url
            ]
            removed = True
        self.notebook_combo.configure(values=list(self._saved_notebooks))
        self.notebook_url_var.set("")
        try:
            self.notebook_combo.set("")
            self.notebook_combo.selection_clear()
        except tk.TclError:
            pass
        saved_ok = self._persist_config_fields(
            notebook_url="",
            saved_notebooks=list(self._saved_notebooks),
        )
        self._refresh_cli_preview()
        suffix = "，并已保存配置" if saved_ok else ""
        if removed:
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 已从常用历史中删除当前笔记本链接（剩余 {len(self._saved_notebooks)} 条）{suffix}。",
            )
        else:
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 已清空当前笔记本 URL（该链接不在常用历史中）{suffix}。",
            )
        return saved_ok

    def clear_notebook_url(self) -> bool:
        """Clear current notebook URL, remove all saved notebook history, and persist immediately."""
        had_url = bool(self.notebook_url_var.get().strip())
        history_count = len(self._saved_notebooks)
        self._saved_notebooks.clear()
        self.notebook_combo.configure(values=[])
        self.notebook_url_var.set("")
        try:
            self.notebook_combo.set("")
            self.notebook_combo.selection_clear()
        except tk.TclError:
            pass
        saved_ok = self._persist_config_fields(
            notebook_url="",
            saved_notebooks=[],
        )
        self._refresh_cli_preview()
        if not had_url and history_count == 0:
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 目标笔记本 URL 与历史记录已为空。",
            )
        else:
            detail = (
                f"目标笔记本 URL 及 {history_count} 条历史记录"
                if history_count > 0
                else "目标笔记本 URL"
            )
            suffix = "，并已保存配置" if saved_ok else ""
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 已清空{detail}{suffix}。",
            )
        return saved_ok

    def clear_auto_run_notebook_path(self) -> bool:
        """Clear local/cloud auto-run notebook path and persist immediately."""
        had_path = bool(self.auto_run_notebook_path_var.get().strip())
        self.auto_run_notebook_path_var.set("")
        saved_ok = self._persist_config_fields(auto_run_notebook_path="")
        self._refresh_cli_preview()
        if had_path:
            suffix = "，并已保存配置" if saved_ok else ""
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 已清空本地/云端笔记路径{suffix}。",
            )
        else:
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 本地/云端笔记路径已为空。",
            )
        return saved_ok

    def _browse_cli_config_file(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title="选择 colab 会话状态文件",
            filetypes=[("JSON / 状态文件", "*.json"), ("所有文件", "*.*")],
        )
        if path:
            self.cli_config_path_var.set(path)

    def _browse_colab_bin(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title="选择 colab 可执行文件",
            filetypes=[("可执行文件", "*.exe;*.cmd;*.bat"), ("所有文件", "*.*")],
        )
        if path:
            self.colab_bin_var.set(path)

    def _browse_auto_run_notebook(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title="选择自动运行的笔记本或脚本",
            filetypes=[
                ("笔记本与脚本", "*.ipynb;*.py"),
                ("Jupyter Notebook", "*.ipynb"),
                ("Python 脚本", "*.py"),
                ("所有文件", "*.*"),
            ],
        )
        if path:
            self.auto_run_notebook_path_var.set(path)

    def _choose_auto_run_cells_dialog(self) -> tk.Toplevel | None:
        """Open a non-blocking dialog to pick which `.ipynb` code cells auto-run after grab success."""
        raw_path = nb_runner._strip_path_quotes(self.auto_run_notebook_path_var.get())
        if not raw_path or not raw_path.lower().endswith(".ipynb"):
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] [AutoRun] 请先选择本地 .ipynb 笔记本文件，或直接在输入框手填单元编号（如 1,2）。",
            )
            return None
        nb_path = Path(raw_path)
        if not nb_path.is_file():
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] [AutoRun] 找不到本地笔记本文件：{nb_path}（也可直接手填单元编号如 1,2）。",
            )
            return None

        plans = nb_runner.inspect_ipynb_plan(nb_path)
        if not plans:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] [AutoRun] 笔记本 {nb_path.name} 中未检测到代码单元，可直接手填单元编号（如 1,2）。",
            )
            return None

        if self._closing or not self.show_popups:
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] [AutoRun] 已解析 {nb_path.name} 共 {len(plans)} 个代码单元（无弹窗模式不弹出勾选窗）。",
            )
            return None

        cur_scope = self._label_to_key(
            self.auto_run_cell_scope_var.get(),
            cfg_mod.AUTO_RUN_CELL_SCOPE_LABELS,
            "all",
        )
        existing_set: set[int] = set()
        raw_spec = self.auto_run_cells_var.get().strip()
        if cur_scope == "selected" and raw_spec:
            try:
                existing_set = set(cfg_mod.parse_auto_run_cells_spec(raw_spec))
            except ValueError:
                existing_set = set()

        palette = THEMES[self.current_theme]
        dlg = tk.Toplevel(self.root)
        self._register_dialog(dlg)
        dlg.title(f"选择抢卡后自动运行单元 - {nb_path.name}")
        dlg.transient(self.root)
        dlg.configure(bg=palette["surface"])
        dlg.geometry("640x440")
        dlg.minsize(500, 320)

        hdr = ttk.Frame(dlg, style="Surface.TFrame", padding=(12, 10, 12, 6))
        hdr.pack(fill="x")
        ttk.Label(
            hdr,
            text=f"笔记本 {nb_path.name}（共 {len(plans)} 个代码单元）：请勾选抢卡成功后自动运行的单元",
            style="Surface.TLabel",
            font=(UI_FONT_FAMILY, 9, "bold"),
            wraplength=600,
            justify="left",
        ).pack(anchor="w")

        body = ttk.Frame(dlg, style="Surface.TFrame", padding=(12, 4, 12, 4))
        body.pack(fill="both", expand=True)
        canvas = tk.Canvas(body, highlightthickness=0, bd=0, bg=palette["surface"])
        vsb = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas, style="Surface.TFrame")
        inner.bind(
            "<Configure>",
            lambda _e: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        cwin = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(cwin, width=e.width))
        canvas.configure(yscrollcommand=vsb.set)
        canvas.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        _bind_dialog_canvas_mousewheel(dlg, canvas)

        cell_checks: list[tuple[Any, tk.BooleanVar]] = []
        themed_rows: list[tuple[tk.Frame, tk.Label, tk.Label]] = []
        for c_plan in plans:
            is_monitor = bool(getattr(c_plan, "is_monitor_cell", False))
            if existing_set:
                init_val = (c_plan.cell_index in existing_set) and not is_monitor
            else:
                init_val = (not c_plan.skipped) and not is_monitor

            c_var = tk.BooleanVar(master=dlg, value=init_val)
            cell_checks.append((c_plan, c_var))

            row_f = tk.Frame(
                inner,
                bg=palette["surface_alt"],
                highlightbackground=palette["border"],
                highlightthickness=1,
                padx=8,
                pady=6,
            )
            row_f.pack(fill="x", padx=2, pady=(0, 6))
            row_f.columnconfigure(1, weight=1)

            ttk.Checkbutton(
                row_f,
                variable=c_var,
                style="Surface.TCheckbutton",
            ).grid(row=0, column=0, rowspan=2, sticky="nw", padx=(0, 6))

            title_lbl = tk.Label(
                row_f,
                text=f"单元 {c_plan.cell_index}: {c_plan.title}",
                bg=palette["surface_alt"],
                fg=palette["fg"],
                font=(UI_FONT_FAMILY, 9, "bold"),
                anchor="w",
                justify="left",
                wraplength=520,
            )
            title_lbl.grid(row=0, column=1, sticky="ew")
            title_lbl.bind("<Button-1>", lambda _e, v=c_var: v.set(not v.get()))

            if is_monitor:
                role_txt = "📊 监控看板，建议在控制台右侧原生面板开启（默认不勾选）"
            elif c_plan.skipped:
                role_txt = "可选单元（默认跳过，可自由勾选纳入自动运行）"
            else:
                role_txt = "核心单元（默认自动运行）"

            role_lbl = tk.Label(
                row_f,
                text=role_txt,
                bg=palette["surface_alt"],
                fg=palette["fg_muted"],
                font=(UI_FONT_FAMILY, 8),
                anchor="w",
            )
            role_lbl.grid(row=1, column=1, sticky="ew", pady=(2, 0))
            themed_rows.append((row_f, title_lbl, role_lbl))

        status_var = tk.StringVar(master=dlg, value="")
        footer = ttk.Frame(dlg, style="Surface.TFrame", padding=(12, 8, 12, 12))
        footer.pack(fill="x")
        ttk.Label(footer, textvariable=status_var, style="Muted.TLabel").pack(side="left")

        def _confirm_cells() -> None:
            picked = [str(c.cell_index) for c, v in cell_checks if v.get()]
            if not picked:
                status_var.set("⚠️ 请至少勾选 1 个自动运行单元")
                return
            self.auto_run_cells_var.set(",".join(picked))
            self.auto_run_cell_scope_var.set(cfg_mod.AUTO_RUN_CELL_SCOPE_LABELS["selected"])
            self._sync_auto_run_cell_scope_ui()
            self._schedule_cli_preview_refresh()
            dlg.destroy()

        ttk.Button(
            footer,
            text="确定",
            style="Accent.TButton",
            command=_confirm_cells,
        ).pack(side="right", padx=(6, 0))
        ttk.Button(
            footer,
            text="取消",
            style="Small.TButton",
            command=dlg.destroy,
        ).pack(side="right")

        dlg_theme_key = id(dlg)

        def _update_dlg_theme(pal: dict[str, Any]) -> None:
            if not dlg.winfo_exists():
                return
            dlg.configure(bg=pal["surface"])
            canvas.configure(bg=pal["surface"])
            for rf, tl, rl in themed_rows:
                rf.configure(bg=pal["surface_alt"], highlightbackground=pal["border"])
                tl.configure(bg=pal["surface_alt"], fg=pal["fg"])
                rl.configure(bg=pal["surface_alt"], fg=pal["fg_muted"])

        self._dialog_theme_updaters[dlg_theme_key] = _update_dlg_theme

        def _on_dlg_destroy(event: tk.Event[Any]) -> None:
            if event.widget is dlg:
                self._dialog_theme_updaters.pop(dlg_theme_key, None)

        dlg.bind("<Destroy>", _on_dlg_destroy, add="+")
        return dlg

    def _open_notebook_params_dialog(self) -> tk.Toplevel | None:
        """Inspect and edit `# @param` form fields of the selected local `.ipynb` notebook."""
        raw_path = nb_runner._strip_path_quotes(self.auto_run_notebook_path_var.get())
        if not raw_path or not raw_path.lower().endswith(".ipynb"):
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] [AutoRun] 请先在「本地/云端笔记路径」中选择一个本地 .ipynb 笔记本文件。",
            )
            return None
        nb_path = Path(raw_path)
        if not nb_path.is_file():
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] [AutoRun] 找不到本地笔记本文件：{nb_path}",
            )
            return None

        plans = nb_runner.inspect_ipynb_plan(nb_path)
        runnable_params = [pf for c in plans if not c.skipped for pf in c.params]
        all_params = [pf for c in plans for pf in c.params]
        if not all_params:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] [AutoRun] 笔记本 {nb_path.name} 中未检测到 # @param 表单参数（或文件不是有效的 .ipynb JSON）。",
            )
            return None
        if self._closing or not self.show_popups:
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] [AutoRun] 已解析 {nb_path.name}：{len(all_params)} 项表单参数（无弹窗模式不弹出参数窗口）。",
            )
            return None

        palette = THEMES[self.current_theme]
        dlg = tk.Toplevel(self.root)
        self._register_dialog(dlg)
        dlg.title(f"笔记参数配置 - {nb_path.name}")
        dlg.transient(self.root)
        dlg.configure(bg=palette["surface"])
        dlg.geometry("760x560")
        dlg.minsize(640, 420)

        header = ttk.Frame(dlg, style="Surface.TFrame", padding=(12, 10, 12, 6))
        header.pack(fill="x")
        run_cnt = sum(1 for c in plans if not c.skipped)
        skip_cnt = sum(1 for c in plans if c.skipped)
        ttk.Label(
            header,
            text=(
                f"文件: {nb_path.name}  |  内核自动运行: {run_cnt} 个单元"
                + (f"，默认跳过 {skip_cnt} 个可选/监控单元" if skip_cnt else "")
                + f"  |  可配置参数: {len(all_params)} 项（核心 {len(runnable_params)} 项）"
            ),
            style="Surface.TLabel",
        ).pack(anchor="w")

        container = ttk.Frame(dlg, style="Surface.TFrame", padding=(12, 4, 12, 4))
        container.pack(fill="both", expand=True)
        canvas = tk.Canvas(
            container, highlightthickness=0, bd=0, bg=palette["surface"]
        )
        vsb = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas, style="Surface.TFrame")
        inner.bind(
            "<Configure>",
            lambda _e: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas_win = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind(
            "<Configure>",
            lambda e: canvas.itemconfigure(canvas_win, width=e.width),
        )
        canvas.configure(yscrollcommand=vsb.set)
        canvas.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        _bind_dialog_canvas_mousewheel(dlg, canvas)

        var_bindings: list[tuple[nb_runner.NotebookParamField, tk.Variable]] = []
        row_idx = 0
        inner.columnconfigure(1, weight=1)
        for cell_plan in plans:
            if not cell_plan.params:
                tag_txt = (
                    f"⏭ 默认跳过（无参数） · 单元 {cell_plan.cell_index}: {cell_plan.title}"
                    if cell_plan.skipped
                    else f"▶ 自动执行（无参数） · 单元 {cell_plan.cell_index}: {cell_plan.title}"
                )
                ttk.Label(
                    inner,
                    text=tag_txt,
                    style="Muted.TLabel",
                ).grid(row=row_idx, column=0, columnspan=2, sticky="w", pady=(8, 2))
                row_idx += 1
                continue
            header_prefix = (
                f"⏭ 默认跳过（调试窗可勾选） · 单元 {cell_plan.cell_index}: {cell_plan.title}"
                if cell_plan.skipped
                else f"▶ 自动执行 · 单元 {cell_plan.cell_index}: {cell_plan.title}"
            )
            ttk.Label(
                inner,
                text=header_prefix,
                style="Muted.TLabel" if cell_plan.skipped else "Surface.TLabel",
                font=(UI_FONT_FAMILY, 9, "bold"),
            ).grid(row=row_idx, column=0, columnspan=2, sticky="w", pady=(8, 4))
            row_idx += 1
            for pf in cell_plan.params:
                ttk.Label(
                    inner, text=pf.name, width=24, anchor="w", style="Surface.TLabel"
                ).grid(row=row_idx, column=0, sticky="w", padx=(6, 8), pady=3)
                if pf.kind == "boolean":
                    v: tk.Variable = tk.BooleanVar(master=dlg, value=bool(pf.value))
                    cb = ttk.Checkbutton(
                        inner,
                        text=pf.comment or "启用",
                        variable=v,
                        style="Surface.TCheckbutton",
                    )
                    cb.grid(row=row_idx, column=1, sticky="w", pady=3)
                elif pf.kind in ("dropdown", "combo") and pf.options:
                    v = tk.StringVar(master=dlg, value=str(pf.value))
                    combo = ttk.Combobox(
                        inner,
                        textvariable=v,
                        values=[str(o) for o in pf.options],
                        state="normal" if pf.kind == "combo" else "readonly",
                    )
                    combo.grid(row=row_idx, column=1, sticky="ew", pady=3)
                else:
                    v = tk.StringVar(master=dlg, value=str(pf.value))
                    entry = ttk.Entry(
                        inner, textvariable=v, show="*" if pf.is_secret else ""
                    )
                    entry.grid(row=row_idx, column=1, sticky="ew", pady=3)
                var_bindings.append((pf, v))
                row_idx += 1
                if pf.comment and pf.kind != "boolean":
                    ttk.Label(
                        inner,
                        text=pf.comment,
                        style="Muted.TLabel",
                        wraplength=520,
                        justify="left",
                    ).grid(row=row_idx, column=1, sticky="w", pady=(0, 3))
                    row_idx += 1

        def _collect_and_save(open_console_after: bool) -> None:
            updates: dict[tuple[int, str], Any] = {}
            for pf, var in var_bindings:
                if pf.kind == "boolean":
                    updates[(pf.cell_index, pf.name)] = bool(var.get())
                elif pf.is_raw:
                    updates[(pf.cell_index, pf.name)] = _parse_raw_param_input(var.get())
                else:
                    updates[(pf.cell_index, pf.name)] = str(var.get())
            try:
                cnt = nb_runner.save_ipynb_param_updates(nb_path, updates)
            except Exception as exc:
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] [AutoRun] 写入笔记本参数失败：{exc}",
                )
                return
            self.append_log(
                "SUCCESS",
                f"[{_format_bjt_clock(self._clock())} BJT] [AutoRun] 已保存 {cnt} 项参数配置至 {nb_path.name}。",
            )
            dlg.destroy()
            if open_console_after:
                self.view_selected_notebook_status_action()

        footer = ttk.Frame(dlg, style="Surface.TFrame", padding=(12, 8, 12, 12))
        footer.pack(fill="x")
        ttk.Button(
            footer,
            text="保存并打开控制台",
            style="Accent.TButton",
            command=lambda: _collect_and_save(True),
        ).pack(side="right", padx=(6, 0))
        ttk.Button(
            footer,
            text="保存至笔记本",
            style="Small.TButton",
            command=lambda: _collect_and_save(False),
        ).pack(side="right", padx=(6, 0))
        ttk.Button(
            footer, text="取消", style="Small.TButton", command=dlg.destroy
        ).pack(side="right")
        dlg.grab_set()
        return dlg

    def copy_autorun_userscript_action(self) -> bool:
        """Copy the Tampermonkey/Violentmonkey auto-run userscript to clipboard."""
        script = nb_runner.build_colab_autorun_userscript()
        ok = self.copy_text_to_clipboard(script)
        if ok:
            self.append_log(
                "SUCCESS",
                f"[{_format_bjt_clock(self._clock())} BJT] 已复制 Colab 自动运行油猴脚本（.user.js）到剪贴板，请在 Tampermonkey / Violentmonkey 新建脚本粘贴安装。",
            )
        else:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 复制油猴脚本到剪贴板失败，请改用「导出油猴脚本...」。",
            )
        return ok

    def export_autorun_userscript_dialog(
        self, dest_path: Path | str | None = None
    ) -> Path | None:
        """Export the Tampermonkey `.user.js` auto-run script to a file."""
        target_path: Path | str | None = dest_path
        if target_path is None:
            chosen = filedialog.asksaveasfilename(
                parent=self.root,
                title="导出 Colab 自动运行油猴脚本",
                defaultextension=".user.js",
                initialfile="colab_autorun.user.js",
                filetypes=[
                    ("Tampermonkey 油猴脚本", "*.user.js"),
                    ("JavaScript 文件", "*.js"),
                    ("所有文件", "*.*"),
                ],
            )
            if not chosen:
                return None
            target_path = chosen
        try:
            saved = nb_runner.export_autorun_userscript(target_path)
        except OSError as exc:
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] 导出油猴脚本失败：{exc}",
            )
            return None
        self.append_log(
            "SUCCESS",
            f"[{_format_bjt_clock(self._clock())} BJT] 已导出 Colab 自动运行油猴脚本至 {saved}",
        )
        return saved

    def _browse_post_exec_script(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title="选择抢卡后自动执行的本地脚本或笔记本",
            filetypes=[
                ("脚本与笔记本", "*.py;*.sh;*.ipynb"),
                ("Python / Shell 脚本", "*.py;*.sh"),
                ("Jupyter Notebook", "*.ipynb"),
                ("所有文件", "*.*"),
            ],
        )
        if path:
            self.post_grab_exec_script_var.set(path)

    def _update_webhook_hint(self) -> None:
        provider = self._label_to_key(
            self.webhook_provider_label_var.get(),
            cfg_mod.WEBHOOK_PROVIDER_LABELS,
            "auto",
        )
        self.webhook_hint_var.set(
            WEBHOOK_HINTS.get(provider, WEBHOOK_HINTS["auto"])
        )

    # ------------------------------------------------------------------
    # Themes & personalization
    # ------------------------------------------------------------------

    def _toggle_theme(self) -> None:
        next_theme = "dark" if self.current_theme == "light" else "light"
        self.apply_theme(next_theme)

    def apply_theme(self, theme_name: str) -> None:
        """Apply `"light"` or `"dark"` theme to all ttk and Tk widgets."""
        normalized = theme_name.strip().lower()
        if normalized not in THEMES:
            raise ValueError(f"Unknown theme: {theme_name!r}")

        self.current_theme = normalized
        if self.theme_var.get() != normalized:
            self.theme_var.set(normalized)
        palette = THEMES[normalized]

        self.theme_toggle_btn.configure(
            text="☀️ 浅色" if normalized == "dark" else "🌙 深色"
        )

        self._configure_ttk_styles(palette)
        self.root.configure(bg=palette["bg"])

        # Dropdown list colors for ttk.Combobox popups
        self.root.option_add("*TCombobox*Listbox.background", palette["input_bg"])
        self.root.option_add("*TCombobox*Listbox.foreground", palette["input_fg"])
        self.root.option_add(
            "*TCombobox*Listbox.selectBackground", palette["select_bg"]
        )
        self.root.option_add(
            "*TCombobox*Listbox.selectForeground", palette["select_fg"]
        )

        for div in self._divider_frames:
            div.configure(bg=palette["border"])

        for tab in self._scrollable_tabs:
            tab.apply_theme(palette["surface"])

        self.priority_listbox.configure(
            bg=palette["input_bg"],
            fg=palette["input_fg"],
            selectbackground=palette["select_bg"],
            selectforeground=palette["select_fg"],
            highlightbackground=palette["border"],
            highlightcolor=palette["accent"],
        )

        self.cli_preview_text.configure(
            bg=palette["input_disabled_bg"],
            fg=palette["fg"],
            insertbackground=palette["fg"],
            selectbackground=palette["select_bg"],
            selectforeground=palette["select_fg"],
        )

        self.log_text.configure(
            bg=palette["log_bg"],
            fg=palette["log_fg"],
            insertbackground=palette["log_fg"],
            selectbackground=palette["select_bg"],
            selectforeground=palette["select_fg"],
        )
        self.log_text.tag_configure("INFO", foreground=palette["log_info"])
        self.log_text.tag_configure("WARN", foreground=palette["log_warn"])
        self.log_text.tag_configure("ERROR", foreground=palette["log_error"])
        self.log_text.tag_configure("SUCCESS", foreground=palette["log_success"])
        self.log_text.tag_configure("TIME", foreground=palette["log_time"])
        self.log_text.tag_configure("DRY", foreground=palette["log_dry"])

        self.sessions_tree.tag_configure(
            "even", background=palette["tree_row_even"], foreground=palette["fg"]
        )
        self.sessions_tree.tag_configure(
            "odd", background=palette["tree_row_odd"], foreground=palette["fg"]
        )

        self._apply_status_pill(self._current_state)

        for updater in list(self._dialog_theme_updaters.values()):
            try:
                updater(palette)
            except tk.TclError:
                pass

    def _configure_ttk_styles(self, p: dict[str, Any]) -> None:
        s = self.style
        s.theme_use("clam")

        s.configure(
            ".",
            background=p["bg"],
            foreground=p["fg"],
            font=(UI_FONT_FAMILY, 9),
            bordercolor=p["border"],
            focuscolor=p["accent"],
        )

        s.configure("TFrame", background=p["bg"])
        s.configure("Card.TFrame", background=p["surface"], relief="flat")
        s.configure("Surface.TFrame", background=p["surface"])
        s.configure("SurfaceAlt.TFrame", background=p["surface_alt"])
        s.configure("Topbar.TFrame", background=p["surface"])

        s.configure("TPanedwindow", background=p["bg"])
        s.configure("Sash", sashthickness=6, gripcount=0, background=p["bg"])

        s.configure(
            "TLabelframe",
            background=p["surface"],
            bordercolor=p["border"],
            lightcolor=p["border"],
            darkcolor=p["border"],
            relief="solid",
        )
        s.configure(
            "TLabelframe.Label",
            background=p["surface"],
            foreground=p["fg"],
            font=(UI_FONT_FAMILY, 9, "bold"),
        )

        s.configure("TLabel", background=p["bg"], foreground=p["fg"])
        s.configure("Surface.TLabel", background=p["surface"], foreground=p["fg"])
        s.configure("Muted.TLabel", background=p["surface"], foreground=p["fg_muted"])
        s.configure(
            "SurfaceAltMuted.TLabel",
            background=p["surface_alt"],
            foreground=p["fg_muted"],
        )
        s.configure(
            "CardTitle.TLabel",
            background=p["surface"],
            foreground=p["fg"],
            font=(UI_FONT_FAMILY, 10, "bold"),
        )
        s.configure(
            "TopTitle.TLabel",
            background=p["surface"],
            foreground=p["fg"],
            font=(UI_FONT_FAMILY, 12, "bold"),
        )
        s.configure("Topbar.TLabel", background=p["surface"], foreground=p["fg"])
        s.configure(
            "TopbarMuted.TLabel", background=p["surface"], foreground=p["fg_muted"]
        )

        for prefix, bg in (
            ("T", p["bg"]),
            ("Surface.T", p["surface"]),
            ("Topbar.T", p["surface"]),
        ):
            s.configure(
                f"{prefix}Checkbutton",
                background=bg,
                foreground=p["fg"],
                indicatorbackground=p["input_bg"],
                indicatorforeground=p["accent"],
            )
            s.map(
                f"{prefix}Checkbutton",
                background=[("active", bg)],
                indicatorbackground=[("selected", p["accent"]), ("active", p["surface_alt"])],
                indicatorforeground=[("selected", "#FFFFFF")],
            )
            s.configure(
                f"{prefix}Radiobutton",
                background=bg,
                foreground=p["fg"],
                indicatorbackground=p["input_bg"],
                indicatorforeground=p["accent"],
            )
            s.map(
                f"{prefix}Radiobutton",
                background=[("active", bg)],
                indicatorbackground=[("selected", p["accent"])],
                indicatorforeground=[("selected", "#FFFFFF")],
            )

        s.configure(
            "TNotebook",
            background=p["surface"],
            bordercolor=p["border"],
            tabmargins=(4, 4, 4, 0),
        )
        s.configure(
            "TNotebook.Tab",
            background=p["surface_alt"],
            foreground=p["fg_muted"],
            padding=(12, 6),
            font=(UI_FONT_FAMILY, 9),
            bordercolor=p["border"],
        )
        s.map(
            "TNotebook.Tab",
            background=[("selected", p["surface"]), ("active", p["secondary_bg"])],
            foreground=[("selected", p["fg"]), ("active", p["fg"])],
            expand=[("selected", [1, 1, 1, 0])],
        )

        s.configure(
            "TEntry",
            fieldbackground=p["input_bg"],
            foreground=p["input_fg"],
            insertcolor=p["input_fg"],
            bordercolor=p["border"],
            lightcolor=p["border"],
            darkcolor=p["border"],
            selectbackground=p["select_bg"],
            selectforeground=p["select_fg"],
            padding=(6, 4),
        )
        s.map("TEntry", bordercolor=[("focus", p["accent"])])

        s.configure(
            "TCombobox",
            fieldbackground=p["input_bg"],
            background=p["secondary_bg"],
            foreground=p["input_fg"],
            arrowcolor=p["fg"],
            bordercolor=p["border"],
            lightcolor=p["border"],
            darkcolor=p["border"],
            selectbackground=p["select_bg"],
            selectforeground=p["select_fg"],
            padding=(6, 3),
        )
        s.map(
            "TCombobox",
            fieldbackground=[("readonly", p["input_bg"])],
            foreground=[("readonly", p["input_fg"])],
            bordercolor=[("focus", p["accent"])],
        )

        s.configure(
            "TSpinbox",
            fieldbackground=p["input_bg"],
            background=p["secondary_bg"],
            foreground=p["input_fg"],
            arrowcolor=p["fg"],
            insertcolor=p["input_fg"],
            bordercolor=p["border"],
            lightcolor=p["border"],
            darkcolor=p["border"],
            selectbackground=p["select_bg"],
            selectforeground=p["select_fg"],
            padding=(6, 3),
        )
        s.map("TSpinbox", bordercolor=[("focus", p["accent"])])

        s.configure(
            "TButton",
            background=p["secondary_bg"],
            foreground=p["fg"],
            bordercolor=p["border"],
            lightcolor=p["border"],
            darkcolor=p["border"],
            padding=(10, 5),
            relief="flat",
        )
        s.map(
            "TButton",
            background=[("disabled", p["surface_alt"]), ("active", p["secondary_hover"])],
            foreground=[("disabled", p["fg_muted"])],
        )

        s.configure(
            "Small.TButton",
            background=p["secondary_bg"],
            foreground=p["fg"],
            bordercolor=p["border"],
            lightcolor=p["border"],
            darkcolor=p["border"],
            padding=(7, 4),
            width=-1,
            relief="flat",
            font=(UI_FONT_FAMILY, 9),
        )
        s.map(
            "Small.TButton",
            background=[("disabled", p["surface_alt"]), ("active", p["secondary_hover"])],
            foreground=[("disabled", p["fg_muted"])],
        )

        s.configure(
            "Compact.TButton",
            background=p["secondary_bg"],
            foreground=p["fg"],
            bordercolor=p["border"],
            lightcolor=p["border"],
            darkcolor=p["border"],
            padding=(4, 3),
            width=-1,
            relief="flat",
            font=(UI_FONT_FAMILY, 9),
        )
        s.map(
            "Compact.TButton",
            background=[("disabled", p["surface_alt"]), ("active", p["secondary_hover"])],
            foreground=[("disabled", p["fg_muted"])],
        )

        s.configure(
            "Topbar.TButton",
            background=p["surface_alt"],
            foreground=p["fg"],
            bordercolor=p["border"],
            padding=(8, 3),
            relief="flat",
            font=(UI_FONT_FAMILY, 9),
        )
        s.map(
            "Topbar.TButton",
            background=[("active", p["secondary_hover"])],
        )

        s.configure(
            "Accent.TButton",
            background=p["accent"],
            foreground=p["accent_fg"],
            bordercolor=p["accent"],
            lightcolor=p["accent"],
            darkcolor=p["accent"],
            padding=(12, 6),
            relief="flat",
            font=(UI_FONT_FAMILY, 9, "bold"),
        )
        s.map(
            "Accent.TButton",
            background=[
                ("disabled", p["secondary_bg"]),
                ("pressed", p["accent_pressed"]),
                ("active", p["accent_hover"]),
            ],
            foreground=[("disabled", p["fg_muted"])],
        )

        s.configure(
            "Danger.TButton",
            background=p["danger"],
            foreground=p["danger_fg"],
            bordercolor=p["danger"],
            lightcolor=p["danger"],
            darkcolor=p["danger"],
            padding=(12, 6),
            relief="flat",
            font=(UI_FONT_FAMILY, 9, "bold"),
        )
        s.map(
            "Danger.TButton",
            background=[
                ("disabled", p["secondary_bg"]),
                ("pressed", p["danger_pressed"]),
                ("active", p["danger_hover"]),
            ],
            foreground=[("disabled", p["fg_muted"])],
        )

        s.configure(
            "Treeview",
            background=p["surface"],
            fieldbackground=p["surface"],
            foreground=p["fg"],
            bordercolor=p["border"],
            lightcolor=p["border"],
            darkcolor=p["border"],
            rowheight=28,
            font=(UI_FONT_FAMILY, 9),
        )
        s.map(
            "Treeview",
            background=[("selected", p["select_bg"])],
            foreground=[("selected", p["select_fg"])],
        )
        s.configure(
            "Treeview.Heading",
            background=p["tree_heading_bg"],
            foreground=p["fg"],
            bordercolor=p["border"],
            relief="flat",
            padding=(6, 5),
            font=(UI_FONT_FAMILY, 9, "bold"),
        )
        s.map(
            "Treeview.Heading",
            background=[("active", p["secondary_hover"])],
        )

        s.configure(
            "Vertical.TScrollbar",
            background=p["secondary_bg"],
            troughcolor=p["surface_alt"],
            bordercolor=p["border"],
            arrowcolor=p["fg_muted"],
        )
        s.map(
            "Vertical.TScrollbar",
            background=[("active", p["secondary_hover"])],
        )

    def _apply_always_on_top(self) -> None:
        try:
            self.root.attributes("-topmost", bool(self.always_on_top_var.get()))
        except tk.TclError:
            pass

    def _apply_log_font_size(self) -> None:
        size = _parse_int_or_invalid(self.log_font_size_var.get(), 0)
        if 8 <= size <= 20:
            try:
                self.log_text.configure(font=(MONO_FONT_FAMILY, size))
            except tk.TclError:
                pass

    # ------------------------------------------------------------------
    # Status pill, stats, clock, logs
    # ------------------------------------------------------------------

    def _apply_status_pill(self, state: str) -> None:
        self._current_state = state
        palette = THEMES[self.current_theme]
        pills: dict[str, tuple[str, str]] = palette["status_pills"]
        bg, fg = pills.get(state, pills["idle"])
        label = STATUS_LABELS.get(state, STATUS_LABELS["idle"])
        try:
            self.status_pill_label.configure(text=label, bg=bg, fg=fg)
        except tk.TclError:
            pass

    def _refresh_stats_label(self) -> None:
        self.stats_var.set(
            f"轮次: {self._round_num} | 已抢: {self._grabbed_count}/{self._target_count}"
        )

    def _insert_log_subline(self, tag: str, subline: str) -> None:
        if subline.startswith("[") and "] " in subline:
            ts_end = subline.find("] ") + 2
            self.log_text.insert(tk.END, subline[:ts_end], ("TIME",))
            self.log_text.insert(tk.END, subline[ts_end:] + "\n", (tag,))
        else:
            self.log_text.insert(tk.END, subline + "\n", (tag,))

    def _compute_log_line_count_o1(self) -> int:
        if self.log_text.compare("end-1c", "==", "1.0"):
            return 0
        end_idx = self.log_text.index("end-1c")
        line_no_s, col_no_s = end_idx.split(".", 1)
        line_no = int(line_no_s)
        col_no = int(col_no_s)
        return line_no if col_no > 0 else max(0, line_no - 1)

    def _trim_log_lines(self) -> None:
        max_lines = _parse_int_or_invalid(self.max_log_lines_var.get(), 1000)
        if not (100 <= max_lines <= 20000):
            max_lines = 1000
        try:
            line_count = self._compute_log_line_count_o1()
            if line_count > max_lines:
                excess = line_count - max_lines
                self.log_text.configure(state="normal")
                self.log_text.delete("1.0", f"{excess + 1}.0")
                self.log_text.configure(state="disabled")
                line_count = self._compute_log_line_count_o1()
            self._log_line_count = line_count
            self.log_count_var.set(f"{self._log_line_count} 行")
        except tk.TclError:
            pass

    def _rebuild_log_view(self) -> None:
        if self._closing:
            return
        max_lines = _parse_int_or_invalid(self.max_log_lines_var.get(), 1000)
        if not (100 <= max_lines <= 20000):
            max_lines = 1000
        filt = self.log_filter_var.get()
        matched = [
            (tag, line)
            for tag, line in self._log_entries
            if _log_matches_filter(tag, filt)
        ]
        if len(matched) > max_lines:
            matched = matched[-max_lines:]
        try:
            self.log_text.configure(state="normal")
            self.log_text.delete("1.0", tk.END)
            for tag, subline in matched:
                self._insert_log_subline(tag, subline)
            self.log_text.configure(state="disabled")
            self._trim_log_lines()
            if self.auto_scroll_log_var.get():
                self.log_text.see(tk.END)
        except tk.TclError:
            pass

    def _record_nb_log_line(
        self, session_name: str, level: str, text: str
    ) -> None:
        """Update in-memory notebook state per line and debounce disk flush (1 s)."""
        sess = (session_name or "").strip()
        if not sess or sess == "?":
            return
        prev = self._session_nb_states.get(sess) or {}
        prev_sig = (
            prev.get("status"),
            prev.get("status_text"),
            prev.get("public_url"),
        )
        updated = nb_runner.apply_session_nb_log_line(prev, level, text)
        self._session_nb_states[sess] = updated
        new_sig = (
            updated.get("status"),
            updated.get("status_text"),
            updated.get("public_url"),
        )
        if new_sig != prev_sig:
            self._refresh_notebook_status_strip()
        self._dirty_nb_state_sessions.add(sess)
        if not self._closing and self._nb_state_flush_after_id is None:
            self._nb_state_flush_after_id = self._schedule_after(
                1000, self._flush_dirty_nb_states
            )

    def _flush_dirty_nb_states(self) -> None:
        """Persist dirty in-memory session notebook states atomically."""
        if self._nb_state_flush_after_id is not None:
            try:
                self.root.after_cancel(self._nb_state_flush_after_id)
            except tk.TclError:
                pass
            self._after_ids.discard(self._nb_state_flush_after_id)
            self._nb_state_flush_after_id = None
        if not self._dirty_nb_state_sessions:
            return
        dirty = list(self._dirty_nb_state_sessions)
        self._dirty_nb_state_sessions.clear()
        for sess in dirty:
            st = self._session_nb_states.get(sess)
            if not st:
                continue
            saved = nb_runner.save_session_nb_state(
                sess,
                st,
                store_path=self._nb_state_store_path,
            )
            if saved and not self._closing:
                self._session_nb_states[sess] = saved

    def append_log(
        self,
        level: str,
        text: str,
        *,
        _mirror_debug: bool = True,
    ) -> None:
        """Append a styled log line to `self.log_text` (must run on main thread)."""
        if self._closing:
            return
        tag = level.upper()
        if tag not in ("INFO", "WARN", "ERROR", "SUCCESS", "DRY"):
            tag = "INFO"
        if tag == "INFO" and "[DRY-RUN]" in text:
            tag = "DRY"

        sublines = text.splitlines() or [""]
        for subline in sublines:
            self._log_entries.append((tag, subline))

        if _log_matches_filter(tag, self.log_filter_var.get()):
            try:
                self.log_text.configure(state="normal")
                for subline in sublines:
                    self._insert_log_subline(tag, subline)
                self.log_text.configure(state="disabled")
                self._trim_log_lines()
                if self.auto_scroll_log_var.get():
                    self.log_text.see(tk.END)
            except tk.TclError:
                pass

        # 将内核自动运行日志持久保存并同步镜像至主界面状态条与独立调试展示窗口
        if _mirror_debug and ("[AutoRun]" in text or "[Kernel]" in text):
            target_sess = self._active_autorun_session
            if not target_sess and len(self._debug_windows) == 1:
                target_sess = next(iter(self._debug_windows.keys()))
            if target_sess:
                self._record_nb_log_line(target_sess, tag, text)
                if target_sess in self._debug_windows:
                    self._append_debug_window_line(target_sess, tag, text)

    def clear_logs(self) -> None:
        self._log_entries.clear()
        try:
            self.log_text.configure(state="normal")
            self.log_text.delete("1.0", tk.END)
            self.log_text.configure(state="disabled")
            self._log_line_count = 0
            self.log_count_var.set("0 行")
        except tk.TclError:
            pass

    def export_logs_dialog(self) -> None:
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title="导出运行日志",
            defaultextension=".log",
            initialfile="colab_auto.log",
            filetypes=[("日志文件", "*.log;*.txt"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            content = _sanitize_exported_log_text(self.log_text.get("1.0", "end-1c"))
            Path(path).write_text(content, encoding="utf-8")
        except OSError as exc:
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] 导出日志失败：{exc}",
            )
            return
        self.append_log(
            "INFO",
            f"[{_format_bjt_clock(self._clock())} BJT] 日志已自动脱敏导出至 {path}",
        )

    # ------------------------------------------------------------------
    # Grabber control
    # ------------------------------------------------------------------

    def toggle_grabbing(self) -> None:
        if self._is_grabbing:
            self.stop_grabbing()
        else:
            self.start_grabbing(dry_run=False)

    def start_grabbing(self, *, dry_run: bool = False) -> bool:
        """Validate UI configuration and launch the background grabber loop."""
        if self._is_grabbing:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 抢卡任务正在运行中。",
            )
            return False

        cfg = self.build_config_from_ui()
        if not self._validate_and_report(cfg):
            return False

        if not dry_run:
            try:
                cfg_mod.save_config(cfg, self.config_path)
            except OSError as exc:
                self.append_log(
                    "WARN",
                    f"[{_format_bjt_clock(self._clock())} BJT] 自动保存配置失败（不影响本次抢卡启动）：{exc}",
                )
            else:
                self.config = cfg

        windows_str = cfg.windows_spec if cfg.enable_windows else "0-24"
        gpus = grabber.parse_gpus(",".join(cfg.selected_accelerators))
        windows = grabber.parse_windows(windows_str)
        request_timeout = float(cfg.request_timeout) if cfg.request_timeout else None
        global_opts = grabber.GlobalCliOptions(
            auth=cfg.auth_mode or None,
            config=cfg.config_path or None,
        )

        self._stop_event = threading.Event()
        self._is_grabbing = True
        self._round_num = 0
        self._grabbed_count = 0
        self._target_count = 1 if dry_run else cfg.target_count
        self._refresh_stats_label()
        self._apply_status_pill("running")
        self.start_stop_btn.configure(text="■ 停止抢卡", style="Danger.TButton")
        self.dry_run_btn.configure(state="disabled")

        if cfg.auto_run_notebook and cfg.auto_run_mode in ("kernel", "both"):
            if not cfg.auto_run_notebook_path.strip() and not cfg.notebook_url.strip():
                self.append_log(
                    "WARN",
                    f"[{_format_bjt_clock(self._clock())} BJT] [AutoRun] 提示：已勾选「抢卡成功后自动运行笔记」，"
                    "但「本地/云端笔记路径」与「目标笔记本 URL」均为空；抢卡后将无法自动执行，建议提前填写本地 .ipynb 路径或 GitHub/Gist 链接。",
                )
            _drive_target_url, drive_target_id = nb_runner.resolve_effective_drive_target(
                cfg.auto_run_notebook_path, cfg.notebook_url
            )
            if drive_target_id:
                path_has_drive = bool(
                    cfg.auto_run_notebook_path.strip()
                    and nb_runner._strip_path_quotes(cfg.auto_run_notebook_path)
                    .lower()
                    .startswith(("http://", "https://"))
                )
                src_hint = (
                    "「本地/云端笔记路径」中填写了 Google Drive 链接"
                    if path_has_drive
                    else "目标链接为 Google Drive（路径为空）"
                )
                mode_label = cfg_mod.AUTO_RUN_MODE_LABELS.get(
                    cfg.auto_run_mode, cfg.auto_run_mode
                )
                hint_action = (
                    "已开启浏览器打开，抢卡后将自动附加 #colab_auto_run=1 交由浏览器油猴脚本触发运行（请确认浏览器已安装 colab_autorun.user.js）；"
                    if cfg.open_browser
                    else "当前未开启浏览器打开且私有 Drive 受 drive.file 策略限制，将无法由内核直链下载；"
                )
                self.append_log(
                    "INFO",
                    f"[{_format_bjt_clock(self._clock())} BJT] [AutoRun] 提示：{src_hint}，且当前「运行方式」为「{mode_label}」。{hint_action}"
                    "如需纯内核免插件执行，建议选择本地 .ipynb 文件或开启挂载 Drive 后填写 /content/drive/... 路径，或切换为「浏览器油猴脚本」模式。",
                )

        stop_evt = self._stop_event

        def _worker() -> None:
            exit_code = 0
            try:
                exit_code = grabber.run_loop(
                    gpus=gpus,
                    interval=cfg.interval,
                    windows=windows,
                    colab_bin=cfg.colab_bin,
                    global_opts=global_opts,
                    session_prefix=cfg.session_prefix or None,
                    high_mem=cfg.high_mem,
                    assign_retries=cfg.assign_retries,
                    retry_backoff=(
                        cfg.retry_backoff if cfg.assign_retries > 0 else None
                    ),
                    skip_occupied=cfg.skip_occupied,
                    reuse_existing=cfg.reuse_existing,
                    reconcile_on_retryable_error=cfg.reconcile_on_retryable_error,
                    reconcile_delay_sec=cfg.reconcile_delay_sec,
                    poll_jitter_sec=cfg.poll_jitter_sec,
                    allow_cpu_fallback=cfg.allow_cpu_fallback,
                    target_count=1 if dry_run else cfg.target_count,
                    request_timeout=request_timeout,
                    subprocess_timeout=cfg.subprocess_timeout,
                    open_browser=cfg.open_browser,
                    notebook_url=cfg.notebook_url or None,
                    bind_notebook_session=cfg.bind_notebook_session,
                    colab_authuser=cfg.colab_authuser,
                    desktop_notify=cfg.desktop_notify,
                    sound=cfg.sound,
                    sound_mode=cfg.sound_mode,
                    voice_notify=cfg.voice_notify,
                    voice_text_template=cfg.voice_text_template or None,
                    warn_high_burn_rate=cfg.warn_high_burn_rate,
                    low_ccu_warn_threshold=cfg.low_ccu_warn_threshold,
                    post_grab_mount_drive=cfg.post_grab_mount_drive,
                    drive_mount_path=cfg.drive_mount_path,
                    post_grab_install_packages=cfg.post_grab_install_packages,
                    post_grab_exec_script=cfg.post_grab_exec_script,
                    post_grab_exec_timeout=cfg.post_grab_exec_timeout,
                    anti_flag_guard=cfg.anti_flag_guard,
                    inter_gpu_delay_sec=cfg.inter_gpu_delay_sec,
                    adaptive_backoff=cfg.adaptive_backoff,
                    max_backoff_sec=cfg.max_backoff_sec,
                    gpu_cooldown_sec=cfg.gpu_cooldown_sec,
                    max_attempts_per_hour=cfg.max_attempts_per_hour,
                    auto_run_notebook=cfg.auto_run_notebook,
                    auto_run_mode=cfg.auto_run_mode,
                    auto_run_notebook_path=cfg.auto_run_notebook_path,
                    auto_run_timeout=cfg.auto_run_timeout,
                    auto_run_continue_on_error=cfg.auto_run_continue_on_error,
                    auto_run_cells=(
                        cfg.auto_run_cells if cfg.auto_run_cell_scope == "selected" else ""
                    ),
                    webhook_url=cfg.webhook_url if cfg.enable_webhook else None,
                    webhook_provider=cfg.webhook_provider,
                    telegram_chat_id=cfg.telegram_chat_id or None,
                    notify_cmd=cfg.notify_cmd if cfg.enable_notify_cmd else None,
                    notify_title_template=cfg.notify_title_template or None,
                    copy_url=cfg.copy_url,
                    clipboard_fn=self._threadsafe_copy_to_clipboard,
                    dry_run=dry_run,
                    once=dry_run,
                    clock=self._clock,
                    runner=self._runner,
                    browser_opener=self._browser_opener,
                    stop_event=stop_evt,
                    log_callback=lambda lvl, line: self._enqueue_event(
                        ("log", (lvl, line))
                    ),
                    status_callback=lambda payload: self._enqueue_event(
                        ("status", payload)
                    ),
                    on_success_callback=lambda res: self._enqueue_event(
                        ("grab_success", (res, cfg.popup_alert, not dry_run))
                    ),
                )
            except Exception as exc:
                self._enqueue_event(
                    (
                        "log",
                        (
                            "ERROR",
                            f"[{_format_bjt_clock(self._clock())} BJT] 抢卡线程异常：{exc}",
                        ),
                    )
                )
                self._enqueue_event(("status", {"state": "error"}))
                exit_code = 1
            finally:
                self._enqueue_event(("grab_finished", exit_code))

        self._grab_thread = threading.Thread(
            target=_worker, name="colab-grabber", daemon=True
        )
        self._grab_thread.start()
        return True

    def stop_grabbing(self) -> None:
        """Signal the running grabber loop to stop."""
        if self._stop_event is not None:
            self._stop_event.set()
        if self._is_grabbing:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 正在停止抢卡，请稍候...",
            )

    # ------------------------------------------------------------------
    # Sessions, quota, OAuth login
    # ------------------------------------------------------------------

    def _build_runtime_global_opts(
        self,
    ) -> tuple[str | None, dict[str, str], grabber.GlobalCliOptions]:
        raw_bin = self.colab_bin_var.get().strip() or "colab"
        resolved_bin = grabber.resolve_colab_bin(raw_bin)
        req_timeout_raw = self.request_timeout_var.get().strip()
        req_timeout: float | None = None
        if req_timeout_raw:
            try:
                parsed = float(req_timeout_raw)
                if parsed > 0:
                    req_timeout = parsed
            except ValueError:
                pass
        env = grabber.build_colab_env(request_timeout=req_timeout)
        auth_val = AUTH_LABEL_TO_VALUE.get(self.auth_mode_label_var.get(), "")
        cfg_val = self.cli_config_path_var.get().strip()
        opts = grabber.GlobalCliOptions(
            auth=auth_val or None, config=cfg_val or None
        )
        return resolved_bin, env, opts

    def _resolve_effective_bin(
        self,
    ) -> tuple[str | None, dict[str, str], grabber.GlobalCliOptions]:
        resolved_bin, env, opts = self._build_runtime_global_opts()
        if resolved_bin is None and self._runner is not subprocess.run:
            raw_bin = self.colab_bin_var.get().strip() or "colab"
            return raw_bin, env, opts
        return resolved_bin, env, opts

    def _run_io_task(
        self,
        fn: Callable[[], None],
        *,
        name: str,
        task_key: str | None = None,
    ) -> bool:
        if self._closing:
            return False
        if self._runner is subprocess.run:
            if task_key:
                with self._inflight_lock:
                    if task_key in self._inflight_tasks:
                        self.append_log(
                            "INFO",
                            f"[{_format_bjt_clock(self._clock())} BJT] 任务 {task_key} 正在执行中，已忽略重复触发。",
                        )
                        return False
                    self._inflight_tasks.add(task_key)

            def _guarded() -> None:
                try:
                    fn()
                finally:
                    if task_key:
                        with self._inflight_lock:
                            self._inflight_tasks.discard(task_key)

            try:
                threading.Thread(target=_guarded, name=name, daemon=True).start()
            except Exception:
                if task_key:
                    with self._inflight_lock:
                        self._inflight_tasks.discard(task_key)
                raise
            return True
        fn()
        return True

    def _record_session_observation(
        self,
        session_name: str,
        hardware: str = "",
        *,
        observed_at: datetime | None = None,
    ) -> None:
        clean_name = session_name.strip() if isinstance(session_name, str) else ""
        if not clean_name or clean_name == "?":
            return
        if clean_name not in self._session_started_at:
            while len(self._session_started_at) >= _SESSION_TRACK_LIMIT:
                oldest_key = next(iter(self._session_started_at))
                self._session_started_at.pop(oldest_key, None)
                self._session_hardware.pop(oldest_key, None)
            ts = observed_at if observed_at is not None else self._clock()
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=grabber.BJT)
            self._session_started_at[clean_name] = ts

        clean_hw = hardware.strip().upper() if isinstance(hardware, str) else ""
        if clean_hw:
            if (
                clean_name not in self._session_hardware
                and len(self._session_hardware) >= _SESSION_TRACK_LIMIT
            ):
                oldest_hw_key = next(iter(self._session_hardware))
                self._session_hardware.pop(oldest_hw_key, None)
            self._session_hardware[clean_name] = clean_hw

    def _effective_session_hardware(self, session: grabber.SessionInfo) -> str:
        hw = session.hardware.strip().upper() if isinstance(session.hardware, str) else ""
        shape = session.shape.strip().upper() if isinstance(session.shape, str) else ""
        if hw == "CPU" and "HIGH" in shape:
            return "CPU-HIGH"
        return hw

    def _format_active_session_usage_estimate(self) -> str:
        target_name = ""
        hw = ""
        sel = self._get_selected_session()
        if sel is not None and sel.name and sel.name != "?":
            target_name = sel.name
            hw = self._effective_session_hardware(sel) or self._session_hardware.get(
                sel.name, ""
            )
        elif self._keep_alive_session:
            target_name = self._keep_alive_session
            hw = self._session_hardware.get(target_name, "")
        elif self._idle_guard_session:
            target_name = self._idle_guard_session
            hw = self._session_hardware.get(target_name, "")
        elif len(self._sessions) == 1 and self._sessions[0].name and self._sessions[0].name != "?":
            target_name = self._sessions[0].name
            hw = self._effective_session_hardware(
                self._sessions[0]
            ) or self._session_hardware.get(target_name, "")

        if not target_name or target_name not in self._session_started_at:
            return ""
        started_at = self._session_started_at[target_name]
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=grabber.BJT)
        elapsed_sec = max(0.0, (now - started_at).total_seconds())
        dur_text = _format_elapsed_duration(elapsed_sec)
        spec = ops.get_hardware_spec(hw) if hw else None
        if spec is not None and spec.est_cu_per_hour > 0:
            est_cu = (elapsed_sec / 3600.0) * spec.est_cu_per_hour
            return f"已运行 {dur_text} · 约 {est_cu:.2f} CU"
        return f"已运行 {dur_text}"

    def _refresh_monitor_status_label(self) -> None:
        parts = [self._keep_alive_status_text, self._idle_guard_status_text]
        if self._last_telemetry_text:
            parts.append(f"遥测: {self._last_telemetry_text}")
        usage_est = self._format_active_session_usage_estimate()
        if usage_est:
            parts.append(usage_est)
        self.monitor_status_var.set("监护状态: " + " | ".join(parts))

    def run_doctor_check(self) -> None:
        """Run passive local diagnostics (`ops.run_doctor`) and log/display report."""
        raw_bin = self.colab_bin_var.get().strip() or "colab"
        cli_cfg = self.cli_config_path_var.get().strip() or None

        def _task() -> None:
            try:
                report = ops.run_doctor(
                    colab_bin=raw_bin,
                    config_path=self.config_path,
                    profiles_dir=self.profiles_dir,
                    cli_config_path=cli_cfg,
                    runner=self._runner,
                )
                self._enqueue_event(("doctor_result", report))
            except Exception as exc:
                self._enqueue_event(
                    (
                        "log",
                        (
                            "ERROR",
                            f"[{_format_bjt_clock(self._clock())} BJT] 环境自检异常：{exc}",
                        ),
                    )
                )

        self._run_io_task(_task, name="colab-doctor", task_key="run_doctor_check")

    def show_hardware_specs(self) -> None:
        """Log and optionally display Colab hardware specs and CU/h reference table."""
        table = ops.format_hardware_specs_table()
        self.append_log(
            "INFO",
            f"[{_format_bjt_clock(self._clock())} BJT] Colab 硬件规格与 CU/h 参考表：\n{table}",
        )
        if self.show_popups:
            self._show_readonly_text_dialog("Colab 硬件规格与参考费率", table)

    def log_startup_prerequisites(
        self,
        *,
        ssh_dir: Path | str | None = None,
        which_fn: Callable[[str], str | None] = shutil.which,
    ) -> ssh_helper.SshPrereqStatus:
        """Passively check local SSH prerequisites at startup and log guidance without popups."""
        st = ssh_helper.check_ssh_prerequisites(ssh_dir=ssh_dir, which_fn=which_fn)
        if not st.ready:
            rsa_hint = (
                "（Colab 不支持 id_rsa，请改用 Ed25519/ECDSA）"
                if st.rsa_only_detected
                else ""
            )
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] [前置提示] {st.summary}{rsa_hint}。"
                "健康探针 / GPU 遥测 / 保活心跳 / 防空烧已支持免 SSH 密钥自动通过内核通道执行；"
                "仅打开独立 SSH 终端需要点击工具栏「SSH 密钥」一键生成 Ed25519 密钥（或运行 `ssh-keygen -t ed25519`）。",
            )
        if (
            (self.config.auth_mode or "").strip().lower() == "adc"
            and not os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        ):
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] [前置提示] 当前配置使用认证模式 adc（--auth adc），"
                "且未检测到 GOOGLE_APPLICATION_CREDENTIALS；普通个人账号如遇 ADC 报错，请在「高级与配置 -> 认证模式 (--auth)」切回「默认(空)」或「oauth2」。",
            )
        return st

    def setup_ssh_key_action(
        self,
        *,
        ssh_dir: Path | str | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        which_fn: Callable[[str], str | None] = shutil.which,
    ) -> bool:
        """Check local SSH public key or generate an Ed25519 key pair without overwriting."""
        st = ssh_helper.check_ssh_prerequisites(ssh_dir=ssh_dir, which_fn=which_fn)
        if st.pubkey_path:
            ssh_note = (
                f"；注意未检测到 ssh 客户端（{st.remediation}）"
                if not st.ssh_bin and st.remediation
                else ""
            )
            msg = f"[OK] 已检测到可用 SSH 公钥 ({st.key_type})：{st.pubkey_path}{ssh_note}"
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] {msg}",
            )
            if self.show_popups:
                popup_text = (
                    f"已检测到可用 SSH 公钥（不读取私钥）：\n类型: {st.key_type}\n路径: {st.pubkey_path}"
                )
                if not st.ssh_bin and st.remediation:
                    popup_text += f"\n\n提示：{st.remediation}"
                messagebox.showinfo("SSH 公钥已就绪", popup_text, parent=self.root)
            return True

        if self.show_popups:
            rsa_hint = (
                "\n注意：当前仅检测到 RSA 密钥（id_rsa），但 google-colab-cli 与 Colab 服务端不支持 ssh-rsa。"
                if st.rsa_only_detected
                else ""
            )
            confirmed = messagebox.askyesno(
                "生成 Ed25519 SSH 密钥",
                f"未检测到可用的 Ed25519 / ECDSA SSH 公钥。{rsa_hint}\n\n"
                "是否立即生成新的 Ed25519 SSH 密钥对（id_ed25519 / id_ed25519.pub，绝不覆盖已有密钥）？",
                parent=self.root,
            )
            if not confirmed:
                self.append_log(
                    "INFO",
                    f"[{_format_bjt_clock(self._clock())} BJT] 已取消生成 SSH 密钥。",
                )
                return False

        ok, _pub_path, result_msg = ssh_helper.generate_ed25519_ssh_key(
            ssh_dir=ssh_dir,
            runner=runner,
            which_fn=which_fn,
        )
        if ok:
            extra_note = (
                "（注意：未检测到 ssh 客户端，打开 SSH 终端前请先安装/启用 OpenSSH 客户端）"
                if not st.ssh_bin
                else ""
            )
            self.append_log(
                "SUCCESS",
                f"[{_format_bjt_clock(self._clock())} BJT] [OK] {result_msg}{extra_note}",
            )
            if self.show_popups:
                messagebox.showinfo(
                    "SSH 密钥已生成",
                    f"{result_msg}{extra_note}\n\n现在可以点击「SSH 终端」连接交互式会话。",
                    parent=self.root,
                )
            return True

        detail = ssh_helper.append_remediation(result_msg, result_msg)
        self.append_log(
            "ERROR",
            f"[{_format_bjt_clock(self._clock())} BJT] {detail}",
        )
        return False

    def refresh_sessions(self) -> None:
        """Query active Colab sessions and update `self.sessions_tree`."""
        resolved_bin, env, opts = self._resolve_effective_bin()
        if resolved_bin is None:
            raw_bin = self.colab_bin_var.get().strip() or "colab"
            err_msg = ssh_helper.append_remediation(
                f"未找到可执行文件 '{raw_bin}'。"
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return

        def _task() -> None:
            ok, sessions, err = grabber.fetch_active_sessions(
                resolved_bin,
                env,
                opts,
                runner=self._runner,
                stop_event=self._op_stop_event,
            )
            self._enqueue_event(("sessions_result", (ok, sessions, err)))

        self._run_io_task(_task, name="colab-sessions", task_key="refresh_sessions")

    def _refresh_selected_session_banner(self) -> None:
        session = self._get_selected_session()
        if session is None:
            self.selected_session_var.set("请在上方列表点击选择一个活跃会话")
            return
        if session.name and session.name != "?":
            self.selected_session_var.set(
                f"当前选中: {session.name} ({session.hardware or '-'})"
            )
        else:
            self.selected_session_var.set(
                f"当前选中: [?] {session.endpoint} ({session.hardware or '-'})"
            )

    def _refresh_notebook_status_strip(self) -> None:
        """Update the main-window embedded Notebook Status Strip for the currently selected session."""
        session = self._get_selected_session()
        if session is None or not session.name or session.name == "?":
            self.nb_status_badge_var.set("⚪ 未选会话")
            self.nb_status_detail_var.set("选中活跃会话即可查看笔记运行状态与外部公网 API")
            self.nb_status_api_url = ""
            try:
                self.nb_status_badge_lbl.configure(bg="#475569")
                self.copy_nb_api_btn.configure(state="disabled")
            except tk.TclError:
                pass
            return

        st = self._session_nb_states.get(session.name) or {}
        status_code = str(st.get("status") or "idle")
        status_text = str(st.get("status_text") or "⚪ 尚未探测/未运行")
        pub_url = str(st.get("public_url") or "").strip()
        preset_id = str(st.get("preset_id") or "").strip()
        drafting = str(st.get("drafting") or "").strip()
        gpu_txt = str(st.get("gpu") or "").strip()

        bg_map = {
            "ready": "#059669",
            "running": "#d97706",
            "error": "#dc2626",
            "stopped": "#64748b",
            "idle": "#475569",
        }
        badge_bg = bg_map.get(status_code, "#475569")

        parts: list[str] = []
        if pub_url:
            parts.append(f"API: {pub_url}")
        if preset_id:
            parts.append(f"模板: {preset_id}")
        if drafting:
            parts.append(f"投机: {drafting}")
        if gpu_txt and not pub_url:
            parts.append(gpu_txt)
        if not parts:
            parts.append("点击「🔄 查状态」探活远端状态，或点「📋 笔记控制台」查看/运行")

        self.nb_status_badge_var.set(status_text)
        self.nb_status_detail_var.set("📓 " + " | ".join(parts))
        self.nb_status_api_url = pub_url
        try:
            self.nb_status_badge_lbl.configure(bg=badge_bg)
            self.copy_nb_api_btn.configure(state="normal" if pub_url else "disabled")
        except tk.TclError:
            pass

    def copy_selected_notebook_api_url(self) -> bool:
        if not self.nb_status_api_url:
            return False
        ok = self.copy_text_to_clipboard(self.nb_status_api_url)
        if ok:
            self.append_log(
                "SUCCESS",
                f"[{_format_bjt_clock(self._clock())} BJT] 已复制外部公网 API 地址到剪贴板（为防止日志外泄，完整地址未写入日志）。",
            )
        return ok

    def probe_selected_notebook_state_action(self, *, quiet: bool = False) -> bool:
        session = self._get_selected_session()
        if session is None or not session.name or session.name == "?":
            if not quiet:
                self.append_log(
                    "WARN",
                    f"[{_format_bjt_clock(self._clock())} BJT] 请先在会话列表中选择一个活跃会话。",
                )
            return False
        self._trigger_remote_notebook_probe(session.name, quiet=quiet)
        return True

    def _trigger_remote_notebook_probe(self, session_name: str, *, quiet: bool = False) -> None:
        sess_key = (session_name or "").strip()
        if not sess_key or sess_key == "?" or self._closing:
            return
        resolved_bin, env, opts = self._resolve_effective_bin()
        if resolved_bin is None:
            return
        self._probed_nb_sessions.add(sess_key)
        if not quiet:
            self.nb_status_badge_var.set("🔄 探活中...")
            try:
                self.nb_status_badge_lbl.configure(bg="#2563eb")
            except tk.TclError:
                pass
        if sess_key in self._debug_windows and not quiet:
            self._append_debug_window_line(
                sess_key, "INFO", f"[{_format_bjt_clock(self._clock())} BJT] 🔄 正在探活会话 {sess_key} 的远端内核与服务状态..."
            )

        def _probe_worker() -> None:
            try:
                snap = nb_runner.probe_session_notebook_state(
                    resolved_bin,
                    sess_key,
                    env,
                    opts,
                    store_path=self._nb_state_store_path,
                    include_cli_history=True,
                    runner=self._runner,
                    stop_event=self._op_stop_event,
                )
            except Exception as exc:
                snap = {
                    "session_name": sess_key,
                    "status": "idle",
                    "status_text": "⚠️ 探活失败",
                    "detail": str(exc),
                }
            self._enqueue_event(("nb_probe_result", (sess_key, snap, quiet)))

        self._run_io_task(
            _probe_worker,
            name=f"colab-nb-probe-{sess_key}",
            task_key=f"nb_probe_{sess_key}",
        )

    def _on_session_selection_changed(
        self, _event: tk.Event[Any] | None = None
    ) -> None:
        self._refresh_selected_session_banner()
        self._refresh_monitor_status_label()
        self._refresh_notebook_status_strip()
        session = self._get_selected_session()
        if (
            session is not None
            and session.name
            and session.name != "?"
            and session.name not in self._probed_nb_sessions
            and self._runner is subprocess.run
        ):
            self._trigger_remote_notebook_probe(session.name, quiet=True)

    def _update_sessions_table(
        self, sessions: list[grabber.SessionInfo]
    ) -> None:
        prev = self._get_selected_session()
        prev_key = (prev.name, prev.endpoint) if prev is not None else None
        prev_ep = prev.endpoint if prev is not None else ""
        self._sessions = list(sessions)
        for item in self._sessions:
            self._record_session_observation(
                item.name, self._effective_session_hardware(item)
            )
        try:
            for item_id in self.sessions_tree.get_children():
                self.sessions_tree.delete(item_id)
            for idx, item in enumerate(self._sessions):
                tag = "even" if idx % 2 == 0 else "odd"
                self.sessions_tree.insert(
                    "",
                    tk.END,
                    iid=str(idx),
                    values=(item.name, item.hardware, item.shape or "-", item.endpoint),
                    tags=(tag,),
                )
            select_iid: str | None = None
            if prev_key is not None:
                for idx, item in enumerate(self._sessions):
                    if (item.name, item.endpoint) == prev_key:
                        select_iid = str(idx)
                        break
                if select_iid is None and prev_ep:
                    for idx, item in enumerate(self._sessions):
                        if item.endpoint == prev_ep:
                            select_iid = str(idx)
                            break
            if select_iid is None and len(self._sessions) == 1:
                select_iid = "0"
            if select_iid is not None:
                self.sessions_tree.selection_set(select_iid)
                self.sessions_tree.focus(select_iid)
        except tk.TclError:
            pass
        self._refresh_selected_session_banner()
        self._refresh_monitor_status_label()

    def _get_selected_session(self) -> grabber.SessionInfo | None:
        try:
            sel = self.sessions_tree.selection()
        except tk.TclError:
            return None
        if not sel:
            return None
        try:
            idx = int(sel[0])
        except ValueError:
            return None
        if 0 <= idx < len(self._sessions):
            return self._sessions[idx]
        return None

    def _find_matching_binding(
        self,
        endpoint: str | None,
        notebook_url: str | None,
        colab_authuser: str = "",
        bindings_path: Path | None = None,
    ) -> binder.SessionBinding | None:
        if not endpoint:
            return None
        binding = binder.get_session_binding(endpoint, path=bindings_path)
        if binding is None:
            return None
        if notebook_url and notebook_url.strip():
            req_target = binder.parse_colab_notebook_target(
                notebook_url, authuser=colab_authuser
            )
            if not req_target.file_id or req_target.file_id != binding.file_id:
                return None
        return binding

    def _resolve_session_url(
        self,
        session: grabber.SessionInfo,
        resolved_bin: str | None,
        env: dict[str, str],
        opts: grabber.GlobalCliOptions,
        notebook_url: str | None,
        *,
        colab_authuser: str = "",
        ensure_binding: bool = False,
        bindings_path: Path | None = None,
    ) -> str | None:
        effective_bindings = (
            bindings_path if bindings_path is not None else self._bindings_path
        )
        matched_binding = self._find_matching_binding(
            session.endpoint,
            notebook_url,
            colab_authuser=colab_authuser,
            bindings_path=effective_bindings,
        )
        if matched_binding is not None:
            if ensure_binding and resolved_bin is not None:
                grabber._ensure_session_binding_for_open(
                    resolved_bin,
                    session.endpoint,
                    env,
                    opts,
                    notebook_url=notebook_url,
                    colab_authuser=colab_authuser,
                    bindings_path=effective_bindings,
                    runner=self._runner,
                )
            return binder.build_bound_notebook_url(
                matched_binding.canonical_url, authuser=colab_authuser
            )

        if notebook_url and session.endpoint:
            return grabber.build_connect_url(
                session.endpoint,
                notebook_url=notebook_url,
                authuser=colab_authuser,
            )
        if resolved_bin is not None:
            return grabber.resolve_connect_url(
                resolved_bin,
                session.name,
                session.endpoint,
                env,
                opts,
                notebook_url=notebook_url,
                colab_authuser=colab_authuser,
                bindings_path=effective_bindings,
                runner=self._runner,
            )
        if session.endpoint:
            return grabber.build_connect_url(
                session.endpoint, authuser=colab_authuser
            )
        return None

    def _maybe_append_autorun_hash(
        self,
        url: str,
        *,
        enabled: bool | None = None,
        mode: str | None = None,
    ) -> str:
        if not url:
            return url
        is_enabled = (
            bool(self.auto_run_notebook_var.get()) if enabled is None else bool(enabled)
        )
        if not is_enabled:
            return url
        resolved_mode = (
            self._label_to_key(
                self.auto_run_mode_label_var.get(),
                cfg_mod.AUTO_RUN_MODE_LABELS,
                "kernel",
            )
            if mode is None
            else mode
        )
        if resolved_mode in ("browser_script", "both"):
            return nb_runner.append_autorun_hash(url)
        return url

    def open_selected_session(self) -> bool:
        """Open the selected active session in the default browser (read-only attach, no autorun hash)."""
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在列表中选择一个活跃会话。",
            )
            return False

        nb_url = self.notebook_url_var.get().strip() or None
        authuser = self.colab_authuser_var.get().strip()
        resolved_bin, env, opts = self._build_runtime_global_opts()
        try:
            matched_binding = self._find_matching_binding(
                session.endpoint,
                nb_url,
                colab_authuser=authuser,
                bindings_path=self._bindings_path,
            )
        except ValueError as exc:
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] 生成直连链接失败：{exc}",
            )
            return False

        if self._runner is not subprocess.run or (
            nb_url and session.endpoint and matched_binding is None
        ):
            try:
                url = self._resolve_session_url(
                    session,
                    resolved_bin,
                    env,
                    opts,
                    nb_url,
                    colab_authuser=authuser,
                )
            except ValueError as exc:
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] 生成直连链接失败：{exc}",
                )
                return False
            if not url:
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] 无法生成会话 {session.name} 的连接链接。",
                )
                return False
            if matched_binding is None:
                self.append_log(
                    "WARN",
                    f"[{_format_bjt_clock(self._clock())} BJT] 提示：会话 {session.name} ({session.endpoint}) 创建时未绑定笔记本 nbh，Colab 网页端可能无法自动切换并显示「未知笔记本 / 已断开」；新抢到的会话开启绑定后可打开即自动接入。",
                )
            grabber.open_session_in_browser(
                url,
                opener=self._browser_opener,
                clock=self._clock,
                log_callback=self.append_log,
            )
            return True

        def _task() -> None:
            try:
                url = self._resolve_session_url(
                    session,
                    resolved_bin,
                    env,
                    opts,
                    nb_url,
                    colab_authuser=authuser,
                    ensure_binding=(matched_binding is not None),
                )
                if matched_binding is None and url:
                    self._enqueue_event(
                        (
                            "log",
                            (
                                "WARN",
                                f"[{_format_bjt_clock(self._clock())} BJT] 提示：会话 {session.name} ({session.endpoint}) 创建时未绑定笔记本 nbh，Colab 网页端可能无法自动切换并显示「未知笔记本 / 已断开」；新抢到的会话开启绑定后可打开即自动接入。",
                            ),
                        )
                    )
                self._enqueue_event(("open_url_ready", (session.name, url, "")))
            except Exception as exc:
                self._enqueue_event(
                    ("open_url_ready", (session.name, None, str(exc)))
                )

        threading.Thread(target=_task, name="colab-open-url", daemon=True).start()
        return True

    def copy_selected_session_url(self) -> bool:
        """Copy the attachable Colab URL of the selected session to clipboard (without autorun hash)."""
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在列表中选择一个活跃会话。",
            )
            return False

        nb_url = self.notebook_url_var.get().strip() or None
        authuser = self.colab_authuser_var.get().strip()
        resolved_bin, env, opts = self._build_runtime_global_opts()
        try:
            matched_binding = self._find_matching_binding(
                session.endpoint,
                nb_url,
                colab_authuser=authuser,
                bindings_path=self._bindings_path,
            )
        except ValueError as exc:
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] 生成直连链接失败：{exc}",
            )
            return False

        if (
            self._runner is not subprocess.run
            or (nb_url and session.endpoint)
            or matched_binding is not None
        ):
            try:
                url = self._resolve_session_url(
                    session,
                    resolved_bin,
                    env,
                    opts,
                    nb_url,
                    colab_authuser=authuser,
                )
            except ValueError as exc:
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] 生成直连链接失败：{exc}",
                )
                return False
            if not url:
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] 无法生成会话 {session.name} 的连接链接。",
                )
                return False
            copied = self.copy_text_to_clipboard(url)
            if copied:
                self.append_log(
                    "INFO",
                    f"[{_format_bjt_clock(self._clock())} BJT] 已复制会话 {session.name} 的直连链接：{url}",
                )
            else:
                self.append_log(
                    "WARN",
                    f"[{_format_bjt_clock(self._clock())} BJT] 复制直连链接失败：{url}",
                )
            return copied

        def _task() -> None:
            try:
                url = self._resolve_session_url(
                    session,
                    resolved_bin,
                    env,
                    opts,
                    nb_url,
                    colab_authuser=authuser,
                )
                self._enqueue_event(("copy_url_ready", (session.name, url, "")))
            except Exception as exc:
                self._enqueue_event(
                    ("copy_url_ready", (session.name, None, str(exc)))
                )

        threading.Thread(target=_task, name="colab-copy-url", daemon=True).start()
        return True

    def open_selected_kernel_debug_window(self) -> bool:
        """Open the dedicated Kernel Debug & Output Console window for the selected session."""
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在会话列表中选择一个活跃会话后再打开内核调试窗口。",
            )
            return False
        self.open_kernel_debug_window(session.name, session_obj=session)
        return True

    def _set_debug_window_status(self, session_name: str, text: str, bg: str) -> None:
        entry = self._debug_windows.get(session_name)
        if not entry:
            return
        win = entry.get("win")
        lbl = entry.get("status_lbl")
        if win is None or lbl is None:
            return
        try:
            if win.winfo_exists():
                lbl.configure(text=text, bg=bg)
        except tk.TclError:
            pass

    def _append_debug_window_line(
        self,
        session_name: str,
        tag: str,
        line: str,
        *,
        replay: bool = False,
    ) -> None:
        entry = self._debug_windows.get(session_name)
        if not entry:
            return
        win = entry.get("win")
        txt = entry.get("log_text")
        if win is None or txt is None:
            return
        try:
            if not win.winfo_exists():
                self._debug_windows.pop(session_name, None)
                return
            t_tag = tag.upper() if isinstance(tag, str) else "INFO"
            if t_tag not in ("INFO", "SUCCESS", "WARN", "ERROR"):
                t_tag = "INFO"
            # 自动探测外部公网 trycloudflare 地址并填入顶部快捷栏（历史回放时仅高亮标签，不覆写实时快捷栏）
            m_url = nb_runner._PUBLIC_URL_RE.search(line)
            if m_url:
                if not replay:
                    base_u = m_url.group(0).rstrip("/")
                    openai_u = base_u if base_u.endswith("/v1") else f"{base_u}/v1"
                    url_var = entry.get("public_url_var")
                    if url_var is not None:
                        url_var.set(openai_u)
                t_tag = "URL"
            if not replay:
                # 自动同步抢卡后后台自动运行的完成/失败状态胶囊与运行状态
                if "笔记自动运行完成" in line or "本地 .ipynb 执行成功" in line:
                    entry["running"] = False
                    entry["post_grab_auto"] = False
                    self._set_debug_window_status(session_name, "✅ 执行完成", "#059669")
                    sync_fn = entry.get("sync_idle_controls")
                    if callable(sync_fn):
                        sync_fn()
                elif "笔记自动运行未成功" in line or "本地 .ipynb 执行失败" in line or "自动执行笔记本超时" in line:
                    entry["running"] = False
                    entry["post_grab_auto"] = False
                    self._set_debug_window_status(session_name, "❌ 执行未成功", "#dc2626")
                    sync_fn = entry.get("sync_idle_controls")
                    if callable(sync_fn):
                        sync_fn()
                elif "正在隔离临时副本并执行" in line or "[colab] Executing cell" in line:
                    self._set_debug_window_status(session_name, "⚡ 内核执行中...", "#d97706")

            lines_to_add = line.splitlines() or [""]
            txt.configure(state="normal")
            for sub in lines_to_add:
                txt.insert(tk.END, sub + "\n", (t_tag,))
            line_count = int(entry.get("line_count", 0)) + len(lines_to_add)
            if line_count > 5000:
                excess = line_count - 5000
                txt.delete("1.0", f"{excess + 1}.0")
                line_count = 5000
            entry["line_count"] = line_count
            txt.configure(state="disabled")
            auto_scr = entry.get("auto_scroll_var")
            if auto_scr is None or bool(auto_scr.get()):
                txt.see(tk.END)
        except tk.TclError:
            pass

    def open_kernel_debug_window(
        self,
        session_name: str,
        *,
        session_obj: grabber.SessionInfo | None = None,
        session_url: str | None = None,
        auto_running: bool = False,
        start_immediately: bool = False,
    ) -> tk.Toplevel | None:
        """Open (or focus) a dedicated 2-pane Kernel Execution & Parameter Debug Window for `session_name`."""
        if self._closing or not self.show_popups:
            return None
        sess_key = (session_name or "").strip()
        if not sess_key or sess_key == "?":
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 无效会话名，无法打开内核调试窗口。",
            )
            return None

        existing = self._debug_windows.get(sess_key)
        if existing is not None:
            old_win = existing.get("win")
            try:
                if old_win is not None and old_win.winfo_exists():
                    if session_url:
                        existing["session_url"] = session_url
                    old_win.deiconify()
                    old_win.lift()
                    old_win.focus_force()
                    if start_immediately and callable(existing.get("trigger_run")):
                        existing["trigger_run"]()
                    return old_win
            except tk.TclError:
                pass
            self._debug_windows.pop(sess_key, None)

        raw_nb_path = nb_runner._strip_path_quotes(self.auto_run_notebook_path_var.get())
        nb_path = Path(raw_nb_path) if raw_nb_path else None
        nb_name = nb_path.name if (nb_path is not None and nb_path.name) else (raw_nb_path or "未指定笔记本")

        palette = THEMES[self.current_theme]
        win = tk.Toplevel(self.root)
        self._register_dialog(win)
        win.title(f"📋 笔记状态与调试控制台 - {sess_key} ({nb_name})")
        win.configure(bg=palette["surface"])
        win.geometry("1180x740")
        win.minsize(920, 560)

        saved_st = self._session_nb_states.get(sess_key) or {}
        run_stop_evt = threading.Event()
        monitor_stop_evt = threading.Event()
        win_close_evt = threading.Event()
        init_pub_url = str(saved_st.get("public_url") or "").strip() or "（等待内核输出或点击「刷新远端状态」自动捕获外部公网 API...）"
        public_url_var = tk.StringVar(master=win, value=init_pub_url)
        auto_scroll_var = tk.BooleanVar(master=win, value=True)
        auto_interrupt_busy_var = tk.BooleanVar(master=win, value=False)
        title_info_var = tk.StringVar(master=win, value=f"会话: {sess_key}  |  笔记: {nb_name}")

        perf_history: deque[dict[str, float]] = deque(maxlen=40)
        perf_state: dict[str, Any] = {
            "active": False,
            "fetching": False,
            "after_id": None,
            "interval_sec": 5.0,
            "stop_evt": monitor_stop_evt,
            "history": perf_history,
            "last_metrics": None,
            "pending_start_after_run": False,
        }

        # ---- 顶部控制栏 ----
        top_bar = ttk.Frame(win, style="Surface.TFrame", padding=(12, 10, 12, 6))
        top_bar.pack(fill="x")

        title_row = ttk.Frame(top_bar, style="Surface.TFrame")
        title_row.pack(fill="x", pady=(0, 6))
        ttk.Label(
            title_row,
            textvariable=title_info_var,
            style="Surface.TLabel",
            font=(UI_FONT_FAMILY, 10, "bold"),
        ).pack(side="left")

        if auto_running:
            init_status_text, init_status_bg = "⚡ 自动运行中...", "#d97706"
        elif saved_st.get("status_text"):
            init_status_text = str(saved_st["status_text"])
            init_status_bg = {
                "ready": "#059669", "running": "#d97706", "error": "#dc2626", "stopped": "#64748b"
            }.get(str(saved_st.get("status") or "idle"), "#475569")
        else:
            init_status_text, init_status_bg = "🟢 空闲就绪", "#059669"
        status_lbl = tk.Label(
            title_row,
            text=init_status_text,
            bg=init_status_bg,
            fg="#ffffff",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=10,
            pady=2,
        )
        status_lbl.pack(side="right")

        action_row = ttk.Frame(top_bar, style="Surface.TFrame")
        action_row.pack(fill="x", pady=(0, 6))

        btn_run_direct = ttk.Button(action_row, text="▶ 运行勾选单元", style="Accent.TButton")
        btn_run_direct.pack(side="left", padx=(0, 6))
        btn_open_web = ttk.Button(action_row, text="🌐 打开笔记手动运行", style="Small.TButton")
        btn_open_web.pack(side="left", padx=(0, 6))
        btn_probe_remote = ttk.Button(
            action_row,
            text="🔄 刷新远端状态",
            style="Small.TButton",
            command=lambda: self._trigger_remote_notebook_probe(sess_key, quiet=False),
        )
        btn_probe_remote.pack(side="left", padx=(0, 6))
        btn_stop = ttk.Button(action_row, text="⏹ 停止当前执行", style="Small.TButton")
        btn_stop.pack(side="left", padx=(0, 6))
        btn_save_only = ttk.Button(action_row, text="💾 仅保存参数", style="Small.TButton")
        btn_save_only.pack(side="left", padx=(0, 6))
        btn_reload = ttk.Button(action_row, text="↻ 重载笔记参数", style="Small.TButton")
        btn_reload.pack(side="left")
        ttk.Checkbutton(
            action_row,
            text="忙时自动中断",
            variable=auto_interrupt_busy_var,
            style="Surface.TCheckbutton",
        ).pack(side="right")

        ttk.Label(
            top_bar,
            text=(
                "💡 操作提示：「▶ 运行勾选单元」保存左侧参数并执行已勾选的非监控单元（含监控单元时将在完成后自动启动右侧实时监控面板）；"
                "也可在左侧单元卡片独立点击「▶ 运行」或「▶ 启动监控」，避免 while True 监控代码阻塞内核。"
            ),
            style="Muted.TLabel",
            wraplength=1120,
            justify="left",
        ).pack(anchor="w", pady=(0, 6))

        # 外部公网 API 快捷栏
        api_bar = ttk.Frame(top_bar, style="Surface.TFrame")
        api_bar.pack(fill="x")
        ttk.Label(api_bar, text="🌍 外部公网 API:", style="Surface.TLabel", font=(UI_FONT_FAMILY, 9, "bold")).pack(side="left", padx=(0, 6))
        api_entry = ttk.Entry(api_bar, textvariable=public_url_var, state="readonly")
        api_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

        def _copy_pub_api() -> None:
            u = public_url_var.get().strip()
            if u.startswith("http"):
                if self.copy_text_to_clipboard(u):
                    self._append_debug_window_line(
                        sess_key,
                        "SUCCESS",
                        "[提示] 已复制外部公网 API 地址到剪贴板（完整地址未写入日志）。",
                    )
            else:
                self._append_debug_window_line(sess_key, "WARN", "[提示] 尚未检测到外部公网 API 地址，请等待内核执行输出。")

        def _visit_pub_api() -> None:
            u = public_url_var.get().strip()
            if u.startswith("http"):
                target_u = f"{u.rstrip('/')}/models" if u.endswith("/v1") else u
                try:
                    opened = bool(self._browser_opener(target_u, new=2))
                except Exception as exc:
                    self._append_debug_window_line(
                        sess_key,
                        "WARN",
                        f"[提示] 打开外部公网 API 检测页失败：{exc}",
                    )
                    return
                if opened:
                    self._append_debug_window_line(
                        sess_key,
                        "INFO",
                        "[提示] 已在浏览器打开外部公网 API 检测页（完整地址未写入日志）。",
                    )
                else:
                    self._append_debug_window_line(
                        sess_key,
                        "WARN",
                        "[提示] 无法在浏览器打开外部公网 API 检测页。",
                    )

        ttk.Button(api_bar, text="📋 复制公网 API", style="Small.TButton", command=_copy_pub_api).pack(side="left", padx=(0, 4))
        ttk.Button(api_bar, text="🌐 访问检测", style="Small.TButton", command=_visit_pub_api).pack(side="left")

        # ---- 主双栏区域（左：多单元独立运行卡片；右：实时输出 + 原生性能监控双标签页） ----
        paned = ttk.PanedWindow(win, orient="horizontal")
        paned.pack(fill="both", expand=True, padx=12, pady=(4, 12))

        left_frame = ttk.LabelFrame(paned, text="🎛️ 笔记单元与可选项调试", padding=(8, 6))
        right_frame = ttk.LabelFrame(paned, text="📟 实时输出与性能监控", padding=(8, 6))
        paned.add(left_frame, weight=2)
        paned.add(right_frame, weight=3)

        # 左侧快捷条
        l_quick_bar = ttk.Frame(left_frame, style="Surface.TFrame")
        l_quick_bar.pack(fill="x", pady=(0, 6))
        btn_sel_all = ttk.Button(l_quick_bar, text="全选", style="Compact.TButton")
        btn_sel_core = ttk.Button(l_quick_bar, text="仅核心", style="Compact.TButton")
        btn_exp_all = ttk.Button(l_quick_bar, text="展开参数", style="Compact.TButton")
        btn_col_all = ttk.Button(l_quick_bar, text="折叠参数", style="Compact.TButton")
        btn_sel_all.pack(side="left", padx=(0, 4))
        btn_sel_core.pack(side="left", padx=(0, 4))
        btn_exp_all.pack(side="left", padx=(0, 4))
        btn_col_all.pack(side="left")

        # 左侧滚动画布
        l_body = ttk.Frame(left_frame, style="Surface.TFrame")
        l_body.pack(fill="both", expand=True)
        l_canvas = tk.Canvas(
            l_body, highlightthickness=0, bd=0, bg=palette["surface"]
        )
        l_vsb = ttk.Scrollbar(l_body, orient="vertical", command=l_canvas.yview)
        l_inner = ttk.Frame(l_canvas, style="Surface.TFrame")
        l_inner.bind("<Configure>", lambda _e: l_canvas.configure(scrollregion=l_canvas.bbox("all")))
        l_win = l_canvas.create_window((0, 0), window=l_inner, anchor="nw")
        l_canvas.bind("<Configure>", lambda e: l_canvas.itemconfigure(l_win, width=e.width))
        l_canvas.configure(yscrollcommand=l_vsb.set)
        l_canvas.pack(side="left", fill="both", expand=True)
        l_vsb.pack(side="right", fill="y")

        # 局部鼠标滚轮：仅当指针位于左侧参数区时滚动左侧画布，不干扰右侧日志及主界面滚轮
        _bind_dialog_canvas_mousewheel(win, l_canvas, scope_widget=left_frame)

        # ---- 右侧双标签页 Notebook ----
        right_nb = ttk.Notebook(right_frame)
        right_nb.pack(fill="both", expand=True)

        # Tab 0: 实时内核输出
        log_tab = ttk.Frame(right_nb, style="Surface.TFrame", padding=(4, 4))
        right_nb.add(log_tab, text="📟 实时内核输出")

        r_tb = ttk.Frame(log_tab, style="Surface.TFrame")
        r_tb.pack(fill="x", pady=(0, 4))
        ttk.Checkbutton(r_tb, text="自动滚屏", variable=auto_scroll_var, style="Surface.TCheckbutton").pack(side="left")

        log_box_frame = ttk.Frame(log_tab, style="Surface.TFrame")
        log_box_frame.pack(fill="both", expand=True)
        dbg_text = tk.Text(
            log_box_frame,
            wrap="word",
            state="disabled",
            bg="#0f172a",
            fg="#e2e8f0",
            insertbackground="#38bdf8",
            font=("Consolas", 10),
            padx=10,
            pady=8,
            relief="flat",
        )
        r_vsb = ttk.Scrollbar(log_box_frame, orient="vertical", command=dbg_text.yview)
        dbg_text.configure(yscrollcommand=r_vsb.set)
        dbg_text.pack(side="left", fill="both", expand=True)
        r_vsb.pack(side="right", fill="y")

        dbg_text.tag_configure("INFO", foreground="#e2e8f0")
        dbg_text.tag_configure("SUCCESS", foreground="#34d399")
        dbg_text.tag_configure("WARN", foreground="#fbbf24")
        dbg_text.tag_configure("ERROR", foreground="#f87171")
        dbg_text.tag_configure("URL", foreground="#38bdf8", font=("Consolas", 10, "bold"))

        def _copy_dbg_log() -> None:
            content = dbg_text.get("1.0", tk.END).strip()
            if content:
                self.copy_text_to_clipboard(content)
                self._append_debug_window_line(sess_key, "SUCCESS", "[提示] 已复制右侧全部调试输出到剪贴板。")

        def _clear_dbg_log() -> None:
            dbg_text.configure(state="normal")
            dbg_text.delete("1.0", tk.END)
            dbg_text.configure(state="disabled")
            cur_entry = self._debug_windows.get(sess_key)
            if cur_entry is not None:
                cur_entry["line_count"] = 0

        ttk.Button(r_tb, text="🧹 清空输出", style="Small.TButton", command=_clear_dbg_log).pack(side="right")
        ttk.Button(r_tb, text="📋 复制输出", style="Small.TButton", command=_copy_dbg_log).pack(side="right", padx=(0, 6))

        # Tab 1: 原生实时性能监控面板
        perf_tab = ttk.Frame(right_nb, style="Surface.TFrame")
        right_nb.add(perf_tab, text="📊 实时性能监控面板")

        perf_canvas = tk.Canvas(
            perf_tab, highlightthickness=0, bd=0, bg=palette["surface"]
        )
        perf_vsb = ttk.Scrollbar(perf_tab, orient="vertical", command=perf_canvas.yview)
        perf_inner = ttk.Frame(perf_canvas, style="Surface.TFrame", padding=(8, 8))
        perf_inner.bind("<Configure>", lambda _e: perf_canvas.configure(scrollregion=perf_canvas.bbox("all")))
        perf_win = perf_canvas.create_window((0, 0), window=perf_inner, anchor="nw")
        perf_canvas.bind("<Configure>", lambda e: perf_canvas.itemconfigure(perf_win, width=e.width))
        perf_canvas.configure(yscrollcommand=perf_vsb.set)
        perf_canvas.pack(side="left", fill="both", expand=True)
        perf_vsb.pack(side="right", fill="y")
        _bind_dialog_canvas_mousewheel(win, perf_canvas, scope_widget=perf_tab)

        # 1) 监控控制条
        perf_interval_var = tk.StringVar(master=win, value="5s")
        perf_meta_var = tk.StringVar(master=win, value="更新: --:--:-- | 通道: -")

        perf_ctrl_bar = ttk.Frame(perf_inner, style="Surface.TFrame")
        perf_ctrl_bar.pack(fill="x", pady=(0, 8))
        monitor_ctrl_btn = ttk.Button(perf_ctrl_bar, text="▶ 启动监控", style="Accent.TButton")
        monitor_ctrl_btn.pack(side="left", padx=(0, 6))
        refresh_now_btn = ttk.Button(perf_ctrl_bar, text="🔄 立即刷新", style="Small.TButton")
        refresh_now_btn.pack(side="left", padx=(0, 8))
        ttk.Label(perf_ctrl_bar, text="刷新间隔:", style="Surface.TLabel").pack(side="left", padx=(0, 4))
        interval_combo = ttk.Combobox(
            perf_ctrl_bar,
            textvariable=perf_interval_var,
            values=["2s", "3s", "5s", "10s", "15s"],
            width=5,
            state="readonly",
        )
        interval_combo.pack(side="left", padx=(0, 6))
        perf_meta_lbl = ttk.Label(
            perf_ctrl_bar, textvariable=perf_meta_var, style="Muted.TLabel", anchor="e"
        )
        perf_meta_lbl.pack(side="right", fill="x", expand=True)

        # 2) 顶部服务状态卡片（深色高对比度看板卡片）
        hero_card = tk.Frame(
            perf_inner,
            bg="#0F172A" if self.current_theme == "light" else "#0B1220",
            highlightbackground="#1E293B" if self.current_theme == "light" else "#334155",
            highlightthickness=1,
            padx=12,
            pady=10,
        )
        hero_card.pack(fill="x", pady=(0, 8))
        hero_top = tk.Frame(hero_card, bg=hero_card.cget("bg"))
        hero_top.pack(fill="x")
        hero_title_var = tk.StringVar(master=win, value="Colab 运行时性能看板")
        hero_title_lbl = tk.Label(
            hero_top,
            textvariable=hero_title_var,
            bg=hero_card.cget("bg"),
            fg="#F8FAFC",
            font=(UI_FONT_FAMILY, 10, "bold"),
            anchor="w",
        )
        hero_title_lbl.pack(side="left", fill="x", expand=True)
        hero_pill_lbl = tk.Label(
            hero_top,
            text="⚪ 等待采集",
            bg="#475569",
            fg="#FFFFFF",
            font=(UI_FONT_FAMILY, 8, "bold"),
            padx=8,
            pady=2,
        )
        hero_pill_lbl.pack(side="right")

        hero_cfg_var = tk.StringVar(
            master=win,
            value=f"会话: {sess_key} · 点击「▶ 启动监控」或「🔄 立即刷新」采集实时状态",
        )
        hero_cfg_lbl = tk.Label(
            hero_card,
            textvariable=hero_cfg_var,
            bg=hero_card.cget("bg"),
            fg="#CBD5E1",
            font=(UI_FONT_FAMILY, 8),
            anchor="w",
            justify="left",
            wraplength=580,
        )
        hero_cfg_lbl.pack(fill="x", pady=(5, 0))

        hero_hint_var = tk.StringVar(master=win, value="")
        hero_hint_lbl = tk.Label(
            hero_card,
            textvariable=hero_hint_var,
            bg=hero_card.cget("bg"),
            fg="#FBBF24",
            font=(UI_FONT_FAMILY, 8),
            anchor="w",
            justify="left",
            wraplength=540,
        )

        def _on_hero_configure(event: tk.Event[Any]) -> None:
            w = int(getattr(event, "width", 0) or 0)
            if w <= 80:
                return
            target_wrap = max(220, w - 32)
            try:
                cur_wrap = int(hero_cfg_lbl.cget("wraplength"))
                if abs(cur_wrap - target_wrap) >= 16:
                    hero_cfg_lbl.configure(wraplength=target_wrap)
                    hero_hint_lbl.configure(wraplength=target_wrap)
            except (tk.TclError, ValueError):
                pass

        hero_card.bind("<Configure>", _on_hero_configure)

        # 3) 2x2 核心 KPI 网格卡片
        kpi_grid = ttk.Frame(perf_inner, style="Surface.TFrame")
        kpi_grid.pack(fill="x", pady=(0, 8))
        kpi_grid.columnconfigure(0, weight=1, uniform="kpi")
        kpi_grid.columnconfigure(1, weight=1, uniform="kpi")

        kpi_cards: list[dict[str, Any]] = []

        def _make_kpi_card(
            row: int,
            col: int,
            hdr_text_or_var: str | tk.StringVar,
            init_val: str,
            init_sub: str,
            accent_key: str,
        ) -> tuple[tk.StringVar, tk.StringVar]:
            card = tk.Frame(
                kpi_grid,
                bg=palette["surface_alt"],
                highlightbackground=palette["border"],
                highlightthickness=1,
                padx=10,
                pady=8,
            )
            pad_x = (0, 4) if col == 0 else (4, 0)
            pad_y = (0, 6) if row == 0 else (0, 0)
            card.grid(row=row, column=col, sticky="nsew", padx=pad_x, pady=pad_y)
            hdr_kw: dict[str, Any] = (
                {"textvariable": hdr_text_or_var}
                if isinstance(hdr_text_or_var, tk.StringVar)
                else {"text": hdr_text_or_var}
            )
            hdr_lbl = tk.Label(
                card,
                bg=palette["surface_alt"],
                fg=palette["fg_muted"],
                font=(UI_FONT_FAMILY, 8),
                anchor="w",
                **hdr_kw,
            )
            hdr_lbl.pack(fill="x")
            val_var = tk.StringVar(master=win, value=init_val)
            val_lbl = tk.Label(
                card,
                textvariable=val_var,
                bg=palette["surface_alt"],
                fg=palette["fg"],
                font=(UI_FONT_FAMILY, 13, "bold"),
                anchor="w",
            )
            val_lbl.pack(fill="x", pady=(2, 2))
            sub_var = tk.StringVar(master=win, value=init_sub)
            sub_lbl = tk.Label(
                card,
                textvariable=sub_var,
                bg=palette["surface_alt"],
                fg=palette["fg_muted"],
                font=(UI_FONT_FAMILY, 8),
                anchor="w",
            )
            sub_lbl.pack(fill="x")
            kpi_cards.append(
                {
                    "card": card,
                    "hdr": hdr_lbl,
                    "val": val_lbl,
                    "sub": sub_lbl,
                    "accent_key": accent_key,
                }
            )
            return val_var, sub_var

        kpi_tok_hdr_var = tk.StringVar(master=win, value="累计 Token 消耗 (0 次请求)")
        kpi_draft_hdr_var = tk.StringVar(master=win, value="投机解码命中率 (-)")

        kpi_decode_val_var, kpi_decode_sub_var = _make_kpi_card(
            0, 0, "最近解码速率 (Decode)", "0.0 tok/s", "最近 Prompt 耗时: 0 ms", "decode"
        )
        kpi_tok_val_var, kpi_tok_sub_var = _make_kpi_card(
            0, 1, kpi_tok_hdr_var, "0", "输入 0 · 输出 0", "tokens"
        )
        kpi_draft_val_var, kpi_draft_sub_var = _make_kpi_card(
            1, 0, kpi_draft_hdr_var, "--", "对话缓存: --", "draft"
        )
        kpi_gpu_val_var, kpi_gpu_sub_var = _make_kpi_card(
            1, 1, "GPU 利用率 / 温度 / 功耗", "0% · 0°C · 0W", "等待采集 GPU 信息", "gpu"
        )

        # 4) 双硬件资源进度条（Canvas 动态绘制）
        bars_card = tk.Frame(
            perf_inner,
            bg=palette["surface_alt"],
            highlightbackground=palette["border"],
            highlightthickness=1,
            padx=10,
            pady=8,
        )
        bars_card.pack(fill="x", pady=(0, 8))

        vram_hdr_row = tk.Frame(bars_card, bg=palette["surface_alt"])
        vram_hdr_row.pack(fill="x")
        vram_title_lbl = tk.Label(
            vram_hdr_row,
            text="GPU 显存 (VRAM)",
            bg=palette["surface_alt"],
            fg=palette["fg"],
            font=(UI_FONT_FAMILY, 8, "bold"),
            anchor="w",
        )
        vram_title_lbl.pack(side="left")
        vram_val_var = tk.StringVar(master=win, value="0.0 / 0.0 GB (0.0%)")
        vram_val_lbl = tk.Label(
            vram_hdr_row,
            textvariable=vram_val_var,
            bg=palette["surface_alt"],
            fg=palette["fg_muted"],
            font=(MONO_FONT_FAMILY, 8),
            anchor="e",
        )
        vram_val_lbl.pack(side="right")
        vram_bar_canvas = tk.Canvas(
            bars_card,
            height=14,
            highlightthickness=0,
            bd=0,
            bg="#E2E8F0" if self.current_theme == "light" else "#0F172A",
        )
        vram_bar_canvas.pack(fill="x", pady=(3, 8))

        ram_hdr_row = tk.Frame(bars_card, bg=palette["surface_alt"])
        ram_hdr_row.pack(fill="x")
        ram_title_var = tk.StringVar(master=win, value="主机 RAM (含 PLE 表) · CPU 0%")
        ram_title_lbl = tk.Label(
            ram_hdr_row,
            textvariable=ram_title_var,
            bg=palette["surface_alt"],
            fg=palette["fg"],
            font=(UI_FONT_FAMILY, 8, "bold"),
            anchor="w",
        )
        ram_title_lbl.pack(side="left")
        ram_val_var = tk.StringVar(master=win, value="0.0 / 0.0 GB (0.0%)")
        ram_val_lbl = tk.Label(
            ram_hdr_row,
            textvariable=ram_val_var,
            bg=palette["surface_alt"],
            fg=palette["fg_muted"],
            font=(MONO_FONT_FAMILY, 8),
            anchor="e",
        )
        ram_val_lbl.pack(side="right")
        ram_bar_canvas = tk.Canvas(
            bars_card,
            height=14,
            highlightthickness=0,
            bd=0,
            bg="#E2E8F0" if self.current_theme == "light" else "#0F172A",
        )
        ram_bar_canvas.pack(fill="x", pady=(3, 2))

        bar_metrics_state = {"vram_pct": 0.0, "ram_pct": 0.0}

        def _draw_single_progress(canvas: tk.Canvas, pct: float, fill_color: str) -> None:
            try:
                if not win.winfo_exists():
                    return
                w = int(canvas.winfo_width())
                h = int(canvas.winfo_height())
            except tk.TclError:
                return
            if w <= 8 or h <= 2:
                return
            canvas.delete("all")
            track_bg = "#E2E8F0" if self.current_theme == "light" else "#0F172A"
            canvas.configure(bg=track_bg)
            canvas.create_rectangle(0, 0, w, h, fill=track_bg, outline="")
            clamped = max(0.0, min(100.0, float(pct)))
            fill_w = int(round(w * (clamped / 100.0)))
            if fill_w > 0:
                canvas.create_rectangle(0, 0, fill_w, h, fill=fill_color, outline="")

        def _redraw_progress_bars() -> None:
            v_pct = bar_metrics_state["vram_pct"]
            r_pct = bar_metrics_state["ram_pct"]
            _draw_single_progress(vram_bar_canvas, v_pct, _vram_bar_color(v_pct))
            _draw_single_progress(ram_bar_canvas, r_pct, "#38bdf8")

        vram_bar_canvas.bind("<Configure>", lambda _e: _redraw_progress_bars())
        ram_bar_canvas.bind("<Configure>", lambda _e: _redraw_progress_bars())

        # 5) 实时性能趋势折线图（Canvas, height=120, 最近 40 次采样）
        chart_card = tk.Frame(
            perf_inner,
            bg=palette["surface_alt"],
            highlightbackground=palette["border"],
            highlightthickness=1,
            padx=10,
            pady=8,
        )
        chart_card.pack(fill="x", pady=(0, 4))

        chart_hdr = tk.Frame(chart_card, bg=palette["surface_alt"])
        chart_hdr.pack(fill="x", pady=(0, 4))
        chart_title_lbl = tk.Label(
            chart_hdr,
            text="📈 实时性能趋势（最近 40 次采样）",
            bg=palette["surface_alt"],
            fg=palette["fg"],
            font=(UI_FONT_FAMILY, 8, "bold"),
            anchor="w",
        )
        chart_title_lbl.pack(side="left")
        chart_peak_var = tk.StringVar(master=win, value="Peak: 0.0 tok/s")
        chart_peak_lbl = tk.Label(
            chart_hdr,
            textvariable=chart_peak_var,
            bg=palette["surface_alt"],
            fg=palette["fg_muted"],
            font=(MONO_FONT_FAMILY, 8, "bold"),
            anchor="e",
        )
        chart_peak_lbl.pack(side="right")

        legend_row = tk.Frame(chart_card, bg=palette["surface_alt"])
        legend_row.pack(fill="x", pady=(0, 4))
        legend_items: list[tk.Label] = []
        for swatch_color, leg_text in (
            ("#a78bfa", "GPU 利用率 %"),
            ("#10b981", "VRAM 占用 %"),
            ("#38bdf8", "Decode 速率 (归一化)"),
        ):
            sw = tk.Frame(legend_row, width=10, height=10, bg=swatch_color)
            sw.pack_propagate(False)
            sw.pack(side="left", padx=(0, 4), pady=2)
            lg = tk.Label(
                legend_row,
                text=leg_text,
                bg=palette["surface_alt"],
                fg=palette["fg_muted"],
                font=(UI_FONT_FAMILY, 8),
            )
            lg.pack(side="left", padx=(0, 12))
            legend_items.append(lg)

        chart_canvas = tk.Canvas(
            chart_card,
            height=120,
            highlightthickness=0,
            bd=0,
            bg="#0F172A" if self.current_theme == "light" else "#0B1220",
        )
        chart_canvas.pack(fill="x")

        def _redraw_perf_chart() -> None:
            try:
                if not win.winfo_exists():
                    return
                w = int(chart_canvas.winfo_width())
                h = int(chart_canvas.winfo_height())
            except tk.TclError:
                return
            if w <= 20 or h <= 20:
                return
            chart_canvas.delete("all")
            plot_bg = "#0F172A" if self.current_theme == "light" else "#0B1220"
            chart_canvas.configure(bg=plot_bg)
            pad_l, pad_r, pad_t, pad_b = 34, 10, 10, 14
            pw = max(10, w - pad_l - pad_r)
            ph = max(10, h - pad_t - pad_b)

            # 网格与百分比刻度
            for pct_mark in (0, 25, 50, 75, 100):
                y = pad_t + ph - (pct_mark / 100.0) * ph
                chart_canvas.create_line(pad_l, y, pad_l + pw, y, fill="#1E293B", dash=(2, 3))
                if pct_mark in (0, 50, 100):
                    chart_canvas.create_text(
                        pad_l - 4,
                        y,
                        text=f"{pct_mark}%",
                        fill="#64748B",
                        anchor="e",
                        font=(MONO_FONT_FAMILY, 7),
                    )

            pts = list(perf_history)
            max_decode = max((pt.get("decode_tok_s", 0.0) for pt in pts), default=0.0)
            chart_peak_var.set(f"Peak: {max_decode:.1f} tok/s")

            if not pts:
                chart_canvas.create_text(
                    pad_l + pw / 2,
                    pad_t + ph / 2,
                    text="暂无采样数据，启动监控或点击「立即刷新」开始采集",
                    fill="#94A3B8",
                    font=(UI_FONT_FAMILY, 8),
                )
                return

            n_pts = len(pts)
            denom = max(1, n_pts - 1)
            xs = [pad_l + (pw * i / denom) for i in range(n_pts)] if n_pts > 1 else [pad_l + pw / 2]

            series_specs: list[tuple[str, list[float]]] = [
                ("#a78bfa", [max(0.0, min(100.0, pt.get("gpu_util_pct", 0.0))) for pt in pts]),
                ("#10b981", [max(0.0, min(100.0, pt.get("vram_pct", 0.0))) for pt in pts]),
                (
                    "#38bdf8",
                    [
                        max(0.0, min(100.0, (pt.get("decode_tok_s", 0.0) / max_decode) * 100.0))
                        if max_decode > 0.0
                        else 0.0
                        for pt in pts
                    ],
                ),
            ]
            for color, vals in series_specs:
                coords: list[float] = []
                for x_pos, val_pct in zip(xs, vals):
                    y_pos = pad_t + ph - (val_pct / 100.0) * ph
                    coords.extend((x_pos, y_pos))
                if len(coords) >= 4:
                    chart_canvas.create_line(
                        *coords, fill=color, width=2, capstyle="round", joinstyle="round"
                    )
                elif len(coords) == 2:
                    cx, cy = coords
                    chart_canvas.create_oval(cx - 3, cy - 3, cx + 3, cy + 3, fill=color, outline="")

        chart_canvas.bind("<Configure>", lambda _e: _redraw_perf_chart())

        def _on_right_tab_changed(_e: Any = None) -> None:
            try:
                if win.winfo_exists() and right_nb.index(right_nb.select()) == 1:
                    win.after_idle(_redraw_progress_bars)
                    win.after_idle(_redraw_perf_chart)
            except tk.TclError:
                pass

        right_nb.bind("<<NotebookTabChanged>>", _on_right_tab_changed)

        cell_check_vars: list[tuple[nb_runner.NotebookCellPlan, tk.BooleanVar]] = []
        param_bindings: list[tuple[nb_runner.NotebookParamField, tk.Variable]] = []
        cell_controls: dict[int, dict[str, Any]] = {}
        themed_cell_cards: list[dict[str, Any]] = []

        def _read_monitor_interval_sec(cell_idx: int | None = None) -> float:
            target_var: tk.Variable | None = None
            fallback_var: tk.Variable | None = None
            for pf, var in param_bindings:
                if pf.name == "REFRESH_INTERVAL_SEC":
                    if cell_idx is not None and pf.cell_index == cell_idx:
                        target_var = var
                        break
                    if fallback_var is None:
                        fallback_var = var
            chosen = target_var or fallback_var
            if chosen is not None:
                try:
                    return _parse_interval_seconds(chosen.get(), default=5.0)
                except tk.TclError:
                    pass
            return _parse_interval_seconds(perf_state.get("interval_sec"), default=5.0)

        def _sync_interval_ui_from_sec(sec: float, *, sync_left_param: bool = False) -> None:
            clamped = _parse_interval_seconds(sec, default=5.0)
            perf_state["interval_sec"] = clamped
            perf_interval_var.set(_format_interval_label(clamped))
            if sync_left_param:
                txt_val = str(int(round(clamped))) if abs(clamped - round(clamped)) < 1e-6 else f"{clamped:g}"
                for pf, var in param_bindings:
                    if pf.name == "REFRESH_INTERVAL_SEC":
                        try:
                            if pf.kind == "dropdown" and pf.options:
                                str_opts = [str(o) for o in pf.options]
                                if txt_val in str_opts:
                                    var.set(txt_val)
                            else:
                                var.set(txt_val)
                        except tk.TclError:
                            pass

        def _sync_monitor_controls() -> None:
            active = bool(perf_state.get("active"))
            try:
                if not win.winfo_exists():
                    return
                monitor_ctrl_btn.configure(text="⏹ 停止监控" if active else "▶ 启动监控")
            except tk.TclError:
                pass
            for ctrl in cell_controls.values():
                if not ctrl.get("is_monitor"):
                    continue
                try:
                    if active:
                        ctrl["action_btn"].configure(text="⏹ 停止监控", state="normal", command=stop_monitor)
                        ctrl["status_lbl"].configure(text="📊 监控中", bg="#059669")
                    else:
                        ctrl["action_btn"].configure(
                            text="▶ 启动监控",
                            state="normal",
                            command=lambda ci=ctrl["plan"].cell_index: _on_monitor_card_start(ci),
                        )
                        ctrl["status_lbl"].configure(text="📊 监控看板", bg="#0284c7")
                except tk.TclError:
                    pass

        def _cancel_monitor_timer() -> None:
            aid = perf_state.get("after_id")
            if aid is not None:
                try:
                    win.after_cancel(aid)
                except tk.TclError:
                    pass
                try:
                    self.root.after_cancel(aid)
                except tk.TclError:
                    pass
                self._after_ids.discard(aid)
                perf_state["after_id"] = None

        def _trigger_perf_poll(*, manual: bool = False) -> None:
            if self._closing or win_close_evt.is_set():
                return
            if not manual and (not perf_state.get("active") or monitor_stop_evt.is_set()):
                return
            if perf_state.get("fetching"):
                return
            resolved_bin, env, opts = self._resolve_effective_bin()
            perf_state["fetching"] = True
            worker_stop = win_close_evt if manual else monitor_stop_evt

            def _perf_worker() -> None:
                try:
                    collect_fn = getattr(nb_runner, "collect_session_performance_metrics", None)
                    if collect_fn is None:
                        metrics: dict[str, Any] = {
                            "ok": False,
                            "session_name": sess_key,
                            "collected_at": _format_bjt_clock(self._clock())[-8:],
                            "kernel_state": "UNKNOWN",
                            "channel": "error",
                            "error": "后端性能采集接口 collect_session_performance_metrics 未就绪",
                        }
                    else:
                        metrics = collect_fn(
                            resolved_bin,
                            sess_key,
                            env,
                            opts,
                            timeout=12.0,
                            runner=self._runner,
                            stop_event=worker_stop,
                        )
                except Exception as exc:
                    metrics = {
                        "ok": False,
                        "session_name": sess_key,
                        "collected_at": _format_bjt_clock(self._clock())[-8:],
                        "kernel_state": "UNKNOWN",
                        "channel": "error",
                        "error": str(exc),
                    }
                if not self._closing and not win_close_evt.is_set():
                    self._enqueue_event(("debug_win_perf", (sess_key, metrics)))

            threading.Thread(
                target=_perf_worker,
                name=f"colab-dbg-perf-{sess_key}",
                daemon=True,
            ).start()

        def _on_monitor_tick() -> None:
            aid = perf_state.get("after_id")
            if aid is not None:
                self._after_ids.discard(aid)
                perf_state["after_id"] = None
            if self._closing or win_close_evt.is_set() or not perf_state.get("active") or monitor_stop_evt.is_set():
                return
            _trigger_perf_poll(manual=False)
            _schedule_monitor_tick()

        def _schedule_monitor_tick() -> None:
            _cancel_monitor_timer()
            if self._closing or win_close_evt.is_set() or not perf_state.get("active") or monitor_stop_evt.is_set():
                return
            delay_ms = max(1000, int(round(float(perf_state.get("interval_sec") or 5.0) * 1000)))
            try:
                if not win.winfo_exists():
                    return
                aid = win.after(delay_ms, _on_monitor_tick)
                perf_state["after_id"] = aid
                self._after_ids.add(aid)
            except tk.TclError:
                perf_state["after_id"] = None

        def start_monitor() -> None:
            if self._closing or win_close_evt.is_set():
                return
            try:
                if not win.winfo_exists():
                    return
            except tk.TclError:
                return
            monitor_stop_evt.clear()
            perf_state["active"] = True
            _sync_monitor_controls()
            _trigger_perf_poll(manual=False)
            _schedule_monitor_tick()

        def stop_monitor() -> None:
            perf_state["active"] = False
            monitor_stop_evt.set()
            _cancel_monitor_timer()
            _sync_monitor_controls()

        def _toggle_monitor() -> None:
            if perf_state.get("active"):
                stop_monitor()
            else:
                start_monitor()

        def _on_monitor_card_start(cell_idx: int) -> None:
            sec = _read_monitor_interval_sec(cell_idx)
            _sync_interval_ui_from_sec(sec)
            try:
                right_nb.select(perf_tab)
            except tk.TclError:
                pass
            start_monitor()

        def _on_interval_selected(_e: Any = None) -> None:
            sec = _parse_interval_seconds(perf_interval_var.get(), default=5.0)
            _sync_interval_ui_from_sec(sec, sync_left_param=True)
            if perf_state.get("active"):
                _schedule_monitor_tick()

        monitor_ctrl_btn.configure(command=_toggle_monitor)
        refresh_now_btn.configure(command=lambda: _trigger_perf_poll(manual=True))
        interval_combo.bind("<<ComboboxSelected>>", _on_interval_selected)

        def _apply_perf_metrics(metrics: Mapping[str, Any]) -> None:
            perf_state["fetching"] = False
            if not isinstance(metrics, Mapping):
                return
            perf_state["last_metrics"] = dict(metrics)
            try:
                if not win.winfo_exists():
                    return
            except tk.TclError:
                return

            collected_at = str(metrics.get("collected_at") or "").strip() or _format_bjt_clock(self._clock())[-8:]
            channel_raw = str(metrics.get("channel") or "-").strip().lower()
            ch_labels = {
                "ssh": "SSH 并发",
                "exec": "内核 Exec",
                "proxy_busy": "忙碌跳过",
                "error": "错误",
            }
            ch_disp = ch_labels.get(channel_raw, channel_raw or "-")
            perf_meta_var.set(f"更新: {collected_at} | 通道: {ch_disp}")

            svc = str(metrics.get("service") or "").strip()
            tag = str(metrics.get("strata_tag") or "").strip()
            mid = str(metrics.get("model_id") or "").strip()
            if svc and tag and tag not in svc:
                title_base = f"{svc} ({tag})"
            elif svc:
                title_base = svc
            elif tag:
                title_base = f"Strata ({tag})"
            else:
                title_base = "Colab 运行时性能看板"
            hero_title_var.set(f"{title_base} · {mid}" if mid else title_base)

            ok = bool(metrics.get("ok"))
            busy_skipped = bool(metrics.get("busy_skipped"))
            service_online = bool(metrics.get("service_online"))
            engine_state = str(metrics.get("engine_state") or "").strip().lower()

            if busy_skipped:
                pill_text, pill_bg = "⚡ 内核忙碌中", "#d97706"
            elif service_online and engine_state == "inferring":
                pill_text, pill_bg = "⚡ 正在推理", "#2563eb"
            elif service_online:
                pill_text, pill_bg = "🟢 空闲就绪", "#059669"
            elif ok:
                pill_text, pill_bg = "🔴 引擎离线/未部署", "#dc2626"
            else:
                pill_text, pill_bg = "❌ 采集失败", "#dc2626"
            hero_pill_lbl.configure(text=pill_text, bg=pill_bg)

            hero_cfg_var.set(_format_perf_config_summary(metrics, sess_key))

            err_msg = str(metrics.get("error") or "").strip()
            if busy_skipped:
                hint_txt = "💡 内核正在执行推理或耗时任务，已跳过代码注入避免阻塞；配置 SSH 密钥后可无缝并发采集。"
            elif err_msg:
                hint_txt = f"⚠️ {err_msg}"
            elif metrics.get("public_url"):
                hint_txt = "🌍 外部公网 API 隧道已在线（地址已同步至顶部快捷栏）"
            else:
                hint_txt = ""
            hero_hint_var.set(hint_txt)
            if hint_txt:
                if not hero_hint_lbl.winfo_manager():
                    hero_hint_lbl.pack(fill="x", pady=(4, 0))
            else:
                if hero_hint_lbl.winfo_manager():
                    hero_hint_lbl.pack_forget()

            inf = metrics.get("inference") if isinstance(metrics.get("inference"), Mapping) else {}
            gpu = metrics.get("gpu") if isinstance(metrics.get("gpu"), Mapping) else {}
            host = metrics.get("host") if isinstance(metrics.get("host"), Mapping) else {}
            prof = metrics.get("profile") if isinstance(metrics.get("profile"), Mapping) else {}

            if not busy_skipped and (ok or not perf_state.get("has_valid_sample")):
                if ok:
                    perf_state["has_valid_sample"] = True
                speed = _safe_float(inf.get("recent_decode_tok_s"), 0.0)
                ttft = _safe_float(inf.get("recent_ttft_ms"), 0.0)
                kpi_decode_val_var.set(f"{speed:.1f} tok/s")
                kpi_decode_sub_var.set(f"最近 Prompt 耗时: {ttft:.0f} ms")

                reqs = _safe_int(inf.get("total_reqs"), 0)
                prompt_t = _safe_int(inf.get("total_prompt_tokens"), 0)
                out_t = _safe_int(inf.get("total_output_tokens"), 0)
                tot_t = (
                    _safe_int(inf.get("total_tokens"), 0)
                    if inf.get("total_tokens") not in (None, "")
                    else (prompt_t + out_t)
                )
                kpi_tok_hdr_var.set(f"累计 Token 消耗 ({reqs} 次请求)")
                kpi_tok_val_var.set(f"{tot_t:,}")
                kpi_tok_sub_var.set(f"输入 {prompt_t:,} · 输出 {out_t:,}")

                drafting_lbl = str(prof.get("drafting") or "").strip() or "-"
                offered = _safe_int(inf.get("drafts_offered"), 0)
                rate_pct = _safe_float(inf.get("draft_rate_pct"), 0.0)
                conv_mib = inf.get("conv_cache_mib")
                kpi_draft_hdr_var.set(f"投机解码命中率 ({drafting_lbl})")
                kpi_draft_val_var.set(f"{rate_pct:.1f}%" if (offered > 0 or rate_pct > 0.0) else "--")
                conv_str = f"{_safe_float(conv_mib):.1f} MiB" if conv_mib not in (None, "") else "--"
                kpi_draft_sub_var.set(f"对话缓存: {conv_str}")

                gpu_util = _safe_float(gpu.get("util_pct"), 0.0)
                gpu_temp = _safe_float(gpu.get("temp_c"), 0.0)
                pwr_draw = _safe_float(gpu.get("power_draw_w"), 0.0)
                pwr_lim = _safe_float(gpu.get("power_limit_w"), 0.0)
                gpu_name = str(gpu.get("name") or "N/A").strip()
                pwr_str = f"{pwr_draw:.0f}/{pwr_lim:.0f}W" if pwr_lim > 0 else f"{pwr_draw:.0f}W"
                kpi_gpu_val_var.set(f"{gpu_util:.0f}% · {gpu_temp:.0f}°C · {pwr_str}")
                kpi_gpu_sub_var.set(gpu_name)

                vram_used = _safe_float(gpu.get("mem_used_gb"), 0.0)
                vram_total = _safe_float(gpu.get("mem_total_gb"), 0.0)
                vram_pct = _safe_float(gpu.get("mem_pct"), 0.0)
                if vram_pct <= 0.0 and vram_total > 0.0 and vram_used > 0.0:
                    vram_pct = (vram_used / vram_total) * 100.0
                vram_val_var.set(f"{vram_used:.1f} / {vram_total:.1f} GB ({vram_pct:.1f}%)")

                ram_used = _safe_float(host.get("ram_used_gb"), 0.0)
                ram_total = _safe_float(host.get("ram_total_gb"), 0.0)
                ram_pct = _safe_float(host.get("ram_pct"), 0.0)
                if ram_pct <= 0.0 and ram_total > 0.0 and ram_used > 0.0:
                    ram_pct = (ram_used / ram_total) * 100.0
                cpu_pct = _safe_float(host.get("cpu_pct"), 0.0)
                ram_title_var.set(f"主机 RAM (含 PLE 表) · CPU {cpu_pct:.0f}%")
                ram_val_var.set(f"{ram_used:.1f} / {ram_total:.1f} GB ({ram_pct:.1f}%)")

                bar_metrics_state["vram_pct"] = vram_pct
                bar_metrics_state["ram_pct"] = ram_pct
                _redraw_progress_bars()

                if ok:
                    perf_history.append(
                        {
                            "gpu_util_pct": gpu_util,
                            "vram_pct": vram_pct,
                            "decode_tok_s": speed,
                        }
                    )
                    _redraw_perf_chart()

        def _apply_dbg_theme(pal: dict[str, Any]) -> None:
            try:
                if not win.winfo_exists():
                    return
                win.configure(bg=pal["surface"])
                l_canvas.configure(bg=pal["surface"])
                perf_canvas.configure(bg=pal["surface"])

                is_light = pal is THEMES.get("light")
                hero_bg = "#0F172A" if is_light else "#0B1220"
                hero_border = "#1E293B" if is_light else "#334155"
                hero_card.configure(bg=hero_bg, highlightbackground=hero_border)
                hero_top.configure(bg=hero_bg)
                hero_title_lbl.configure(bg=hero_bg)
                hero_cfg_lbl.configure(bg=hero_bg)
                hero_hint_lbl.configure(bg=hero_bg)

                accent_map = {
                    "decode": "#0284C7" if is_light else "#38BDF8",
                    "tokens": pal["fg"],
                    "draft": "#059669" if is_light else "#34D399",
                    "gpu": "#7C3AED" if is_light else "#C084FC",
                }
                for kc in kpi_cards:
                    kc["card"].configure(bg=pal["surface_alt"], highlightbackground=pal["border"])
                    kc["hdr"].configure(bg=pal["surface_alt"], fg=pal["fg_muted"])
                    kc["val"].configure(bg=pal["surface_alt"], fg=accent_map.get(kc["accent_key"], pal["fg"]))
                    kc["sub"].configure(bg=pal["surface_alt"], fg=pal["fg_muted"])

                for w_bg in (bars_card, vram_hdr_row, ram_hdr_row, chart_card, chart_hdr, legend_row):
                    w_bg.configure(bg=pal["surface_alt"])
                bars_card.configure(highlightbackground=pal["border"])
                chart_card.configure(highlightbackground=pal["border"])
                vram_title_lbl.configure(bg=pal["surface_alt"], fg=pal["fg"])
                vram_val_lbl.configure(bg=pal["surface_alt"], fg=pal["fg_muted"])
                ram_title_lbl.configure(bg=pal["surface_alt"], fg=pal["fg"])
                ram_val_lbl.configure(bg=pal["surface_alt"], fg=pal["fg_muted"])
                chart_title_lbl.configure(bg=pal["surface_alt"], fg=pal["fg"])
                chart_peak_lbl.configure(bg=pal["surface_alt"], fg=pal["fg_muted"])
                for lg in legend_items:
                    lg.configure(bg=pal["surface_alt"], fg=pal["fg_muted"])

                for tc in themed_cell_cards:
                    tc["card"].configure(bg=pal["surface"], highlightbackground=pal["border"])
                    tc["hdr"].configure(bg=pal["surface"])
                    tc["meta"].configure(bg=pal["surface"])
                    tc["title"].configure(bg=pal["surface"], fg=pal["fg"])
                    tc["role"].configure(bg=pal["surface"], fg=pal["fg_muted"])

                _redraw_progress_bars()
                _redraw_perf_chart()
            except tk.TclError:
                pass

        dbg_theme_key = id(win)
        self._dialog_theme_updaters[dbg_theme_key] = _apply_dbg_theme

        def _sync_idle_controls() -> None:
            for idx, ctrl in cell_controls.items():
                if ctrl.get("is_monitor"):
                    continue
                try:
                    ctrl["action_btn"].configure(
                        text="▶ 运行",
                        state="normal",
                        command=lambda ci=idx: _run_cells([ci]),
                    )
                except tk.TclError:
                    pass

        def _populate_left_panel() -> None:
            for child in l_inner.winfo_children():
                child.destroy()
            cell_check_vars.clear()
            param_bindings.clear()
            cell_controls.clear()
            themed_cell_cards.clear()

            cur_pal = THEMES[self.current_theme]
            cur_raw = nb_runner._strip_path_quotes(self.auto_run_notebook_path_var.get())
            cur_path = Path(cur_raw) if cur_raw else None
            cur_name = (
                cur_path.name
                if (cur_path is not None and cur_path.name)
                else (cur_raw or "未指定笔记本")
            )
            try:
                win.title(f"📋 笔记状态与调试控制台 - {sess_key} ({cur_name})")
                title_info_var.set(f"会话: {sess_key}  |  笔记: {cur_name}")
            except tk.TclError:
                pass
            if cur_path is None or not cur_path.is_file() or cur_path.suffix.lower() != ".ipynb":
                ttk.Label(
                    l_inner,
                    text=(
                        f"当前路径不是本地 .ipynb 文件（{cur_raw or '未配置'}）。\n"
                        "仍可点击上方「▶ 运行勾选单元」或「🌐 打开笔记手动运行」，\n"
                        "如需调试表单选项，请在主界面选择本地 .ipynb 文件后点「↻ 重载笔记参数」。"
                    ),
                    style="Muted.TLabel",
                    wraplength=390,
                    justify="left",
                ).pack(anchor="w", padx=6, pady=8)
                return

            plans = nb_runner.inspect_ipynb_plan(cur_path)
            if not plans:
                ttk.Label(l_inner, text="未在笔记本中检测到代码单元。", style="Muted.TLabel").pack(anchor="w", padx=6, pady=8)
                return

            cur_entry = self._debug_windows.get(sess_key) or {}
            is_running_now = bool(cur_entry.get("running"))
            running_set = set(cur_entry.get("running_cells") or ())

            raw_scope_val = str(self.auto_run_cell_scope_var.get() or "").strip()
            cur_scope = (
                "selected"
                if raw_scope_val.lower() == "selected"
                else self._label_to_key(
                    raw_scope_val,
                    cfg_mod.AUTO_RUN_CELL_SCOPE_LABELS,
                    "all",
                )
            )
            cfg_selected: set[int] = set()
            raw_cells_spec = str(self.auto_run_cells_var.get() or "").strip()
            if cur_scope == "selected" and raw_cells_spec:
                try:
                    cfg_selected = set(cfg_mod.parse_auto_run_cells_spec(raw_cells_spec))
                except ValueError:
                    cfg_selected = set()

            for c_plan in plans:
                is_monitor = bool(getattr(c_plan, "is_monitor_cell", False))
                default_checked = (
                    (c_plan.cell_index in cfg_selected)
                    if cfg_selected
                    else (not c_plan.skipped)
                )
                c_var = tk.BooleanVar(master=win, value=default_checked)
                cell_check_vars.append((c_plan, c_var))

                card = tk.Frame(
                    l_inner,
                    bg=cur_pal["surface"],
                    highlightbackground=cur_pal["border"],
                    highlightthickness=1,
                    bd=0,
                )
                card.pack(fill="x", padx=2, pady=(0, 8))

                hdr_row = tk.Frame(card, bg=cur_pal["surface"])
                hdr_row.pack(fill="x", padx=6, pady=(6, 2))
                hdr_row.columnconfigure(1, weight=1)

                ttk.Checkbutton(hdr_row, variable=c_var, style="Surface.TCheckbutton").grid(
                    row=0, column=0, sticky="nw", padx=(0, 4)
                )
                title_lbl = tk.Label(
                    hdr_row,
                    text=f"单元 {c_plan.cell_index}: {c_plan.title}",
                    bg=cur_pal["surface"],
                    fg=cur_pal["fg"],
                    font=(UI_FONT_FAMILY, 9, "bold"),
                    anchor="w",
                    justify="left",
                    wraplength=210,
                )
                title_lbl.grid(row=0, column=1, sticky="ew", padx=(0, 6))
                title_lbl.bind("<Button-1>", lambda _e, v=c_var: v.set(not v.get()))

                if is_monitor:
                    mon_active = bool(perf_state.get("active"))
                    init_badge = ("📊 监控中", "#059669") if mon_active else ("📊 监控看板", "#0284c7")
                    btn_text = "⏹ 停止监控" if mon_active else "▶ 启动监控"
                    btn_state = "normal"
                    btn_cmd = stop_monitor if mon_active else (lambda ci=c_plan.cell_index: _on_monitor_card_start(ci))
                else:
                    if is_running_now and c_plan.cell_index in running_set:
                        init_badge = ("⚡ 运行中", "#d97706")
                        btn_text = "⏹ 停止"
                        btn_state = "normal"
                        btn_cmd = _stop_current_run
                    elif is_running_now:
                        init_badge = ("⚪ 空闲", "#475569")
                        btn_text = "▶ 运行"
                        btn_state = "disabled"
                        btn_cmd = lambda ci=c_plan.cell_index: _run_cells([ci])
                    else:
                        init_badge = ("⚪ 空闲", "#475569")
                        btn_text = "▶ 运行"
                        btn_state = "normal"
                        btn_cmd = lambda ci=c_plan.cell_index: _run_cells([ci])

                cell_status_lbl = tk.Label(
                    hdr_row,
                    text=init_badge[0],
                    bg=init_badge[1],
                    fg="#ffffff",
                    font=(UI_FONT_FAMILY, 8, "bold"),
                    padx=6,
                    pady=1,
                )
                cell_status_lbl.grid(row=0, column=2, sticky="ne", padx=(0, 4))

                cell_action_btn = ttk.Button(
                    hdr_row,
                    text=btn_text,
                    style="Compact.TButton",
                    state=btn_state,
                    command=btn_cmd,
                )
                cell_action_btn.grid(row=0, column=3, sticky="ne")

                meta_row = tk.Frame(card, bg=cur_pal["surface"])
                meta_row.pack(fill="x", padx=8, pady=(0, 4))
                if is_monitor:
                    role_text = "性能监控 · 原生看板轮询（不阻塞内核）"
                elif c_plan.skipped:
                    role_text = "可选单元 · 默认跳过（可单独勾选调试）"
                else:
                    role_text = "核心单元 · 默认运行"
                role_lbl = tk.Label(
                    meta_row,
                    text=role_text,
                    bg=cur_pal["surface"],
                    fg=cur_pal["fg_muted"],
                    font=(UI_FONT_FAMILY, 8),
                    anchor="w",
                )
                role_lbl.pack(side="left", fill="x", expand=True)

                themed_cell_cards.append(
                    {
                        "card": card,
                        "hdr": hdr_row,
                        "meta": meta_row,
                        "title": title_lbl,
                        "role": role_lbl,
                    }
                )

                p_grid: ttk.Frame | None = None
                toggle_btn: ttk.Button | None = None
                expanded_default = False
                set_expanded_fn: Callable[[bool], None] | None = None

                if c_plan.params:
                    n_params = len(c_plan.params)
                    expanded_default = (not c_plan.skipped) or (n_params <= 3)
                    p_grid = ttk.Frame(card, style="Surface.TFrame")
                    p_grid.columnconfigure(1, weight=1)
                    r = 0
                    for pf in c_plan.params:
                        ttk.Label(p_grid, text=pf.name, width=21, anchor="w", style="Surface.TLabel").grid(
                            row=r, column=0, sticky="w", padx=(2, 6), pady=2
                        )
                        if pf.kind == "boolean":
                            v: tk.Variable = tk.BooleanVar(master=win, value=bool(pf.value))
                            ttk.Checkbutton(p_grid, text=pf.comment[:46] or "启用", variable=v, style="Surface.TCheckbutton").grid(
                                row=r, column=1, sticky="w", pady=2
                            )
                        elif pf.kind in ("dropdown", "combo") and pf.options:
                            v = tk.StringVar(master=win, value=str(pf.value))
                            ttk.Combobox(
                                p_grid,
                                textvariable=v,
                                values=[str(o) for o in pf.options],
                                state="normal" if pf.kind == "combo" else "readonly",
                            ).grid(row=r, column=1, sticky="ew", pady=2)
                        else:
                            v = tk.StringVar(master=win, value=str(pf.value))
                            ttk.Entry(p_grid, textvariable=v, show="*" if pf.is_secret else "").grid(
                                row=r, column=1, sticky="ew", pady=2
                            )
                        param_bindings.append((pf, v))
                        r += 1
                        if pf.comment and pf.kind != "boolean":
                            ttk.Label(p_grid, text=pf.comment, style="Muted.TLabel", wraplength=210, justify="left").grid(
                                row=r, column=1, sticky="w", pady=(0, 3)
                            )
                            r += 1

                    toggle_btn = ttk.Button(
                        meta_row,
                        text=f"▾ 参数({n_params})" if expanded_default else f"▸ 参数({n_params})",
                        style="Compact.TButton",
                    )
                    toggle_btn.pack(side="right")

                    ctrl_ref: dict[str, Any] = {
                        "plan": c_plan,
                        "var": c_var,
                        "is_monitor": is_monitor,
                        "card": card,
                        "status_lbl": cell_status_lbl,
                        "action_btn": cell_action_btn,
                        "params_frame": p_grid,
                        "params_toggle_btn": toggle_btn,
                        "params_expanded": expanded_default,
                    }

                    def _set_expanded(
                        expand: bool,
                        *,
                        _grid: ttk.Frame = p_grid,
                        _btn: ttk.Button = toggle_btn,
                        _n: int = n_params,
                        _ctrl: dict[str, Any] = ctrl_ref,
                    ) -> None:
                        _ctrl["params_expanded"] = bool(expand)
                        if expand:
                            if not _grid.winfo_manager():
                                _grid.pack(fill="x", padx=6, pady=(2, 6))
                            _btn.configure(text=f"▾ 参数({_n})")
                        else:
                            if _grid.winfo_manager():
                                _grid.pack_forget()
                            _btn.configure(text=f"▸ 参数({_n})")
                        try:
                            l_inner.update_idletasks()
                            l_canvas.configure(scrollregion=l_canvas.bbox("all"))
                        except tk.TclError:
                            pass

                    ctrl_ref["set_params_expanded"] = _set_expanded
                    toggle_btn.configure(command=lambda _c=ctrl_ref, _fn=_set_expanded: _fn(not _c["params_expanded"]))
                    if expanded_default:
                        p_grid.pack(fill="x", padx=6, pady=(2, 6))
                    cell_controls[c_plan.cell_index] = ctrl_ref
                else:
                    cell_controls[c_plan.cell_index] = {
                        "plan": c_plan,
                        "var": c_var,
                        "is_monitor": is_monitor,
                        "card": card,
                        "status_lbl": cell_status_lbl,
                        "action_btn": cell_action_btn,
                        "params_frame": None,
                        "params_toggle_btn": None,
                        "params_expanded": False,
                        "set_params_expanded": None,
                    }

            if not perf_state.get("active"):
                _sync_interval_ui_from_sec(_read_monitor_interval_sec())
            if is_running_now:
                for idx, ctrl in cell_controls.items():
                    if not ctrl.get("is_monitor") and idx not in running_set:
                        try:
                            ctrl["action_btn"].configure(state="disabled")
                        except tk.TclError:
                            pass
            try:
                l_inner.update_idletasks()
                l_canvas.configure(scrollregion=l_canvas.bbox("all"))
            except tk.TclError:
                pass

        def _select_all_cells() -> None:
            for _plan, var in cell_check_vars:
                var.set(True)

        def _select_core_cells() -> None:
            for plan, var in cell_check_vars:
                var.set(not plan.skipped)

        def _set_all_params_expanded(expand: bool) -> None:
            for ctrl in cell_controls.values():
                fn = ctrl.get("set_params_expanded")
                if callable(fn):
                    fn(expand)

        btn_sel_all.configure(command=_select_all_cells)
        btn_sel_core.configure(command=_select_core_cells)
        btn_exp_all.configure(command=lambda: _set_all_params_expanded(True))
        btn_col_all.configure(command=lambda: _set_all_params_expanded(False))

        def _save_left_params(*, silent_if_none: bool = False) -> bool:
            cur_raw = nb_runner._strip_path_quotes(self.auto_run_notebook_path_var.get())
            cur_path = Path(cur_raw) if cur_raw else None
            if cur_path is None or not cur_path.is_file() or cur_path.suffix.lower() != ".ipynb" or not param_bindings:
                if not silent_if_none:
                    self._append_debug_window_line(sess_key, "WARN", "[参数] 当前无本地 .ipynb 表单参数可保存。")
                return True
            updates: dict[tuple[int, str], Any] = {}
            for pf, var in param_bindings:
                if pf.kind == "boolean":
                    updates[(pf.cell_index, pf.name)] = bool(var.get())
                elif pf.is_raw:
                    updates[(pf.cell_index, pf.name)] = _parse_raw_param_input(var.get())
                else:
                    updates[(pf.cell_index, pf.name)] = str(var.get())
            try:
                cnt = nb_runner.save_ipynb_param_updates(cur_path, updates)
            except Exception as exc:
                self._append_debug_window_line(sess_key, "ERROR", f"[参数] 保存参数至 {cur_path.name} 失败：{exc}")
                return False
            self._append_debug_window_line(sess_key, "SUCCESS", f"[参数] 已保存 {cnt} 项配置至 {cur_path.name}。")
            return True

        def _open_web_manual() -> None:
            entry = self._debug_windows.get(sess_key) or {}
            known_url = entry.get("session_url")
            if known_url:
                manual_url = nb_runner.strip_autorun_hash(str(known_url))
                self._append_debug_window_line(sess_key, "INFO", f"[网页打开] 正在浏览器打开手动运行地址: {manual_url}")
                grabber.open_session_in_browser(manual_url, opener=self._browser_opener, clock=self._clock, log_callback=self.append_log)
                return
            resolved_bin, env, opts = self._resolve_effective_bin()
            cfg = self.build_config_from_ui()
            target_sess_obj = session_obj or next((s for s in self._sessions if s.name == sess_key), None)
            if target_sess_obj is None:
                target_sess_obj = grabber.SessionInfo(name=sess_key, endpoint="", hardware="", raw_line=sess_key)
            self._append_debug_window_line(sess_key, "INFO", f"[网页打开] 正在解析会话 {sess_key} 的 Colab 网页链接...")

            def _resolve_and_open() -> None:
                try:
                    url = self._resolve_session_url(
                        target_sess_obj,
                        resolved_bin,
                        env,
                        opts,
                        cfg.notebook_url or None,
                        colab_authuser=cfg.colab_authuser,
                    )
                except Exception as exc:
                    self._enqueue_event(("debug_win_log", (sess_key, "ERROR", f"[网页打开] 解析链接失败：{exc}")))
                    return
                if not url:
                    self._enqueue_event(("debug_win_log", (sess_key, "WARN", f"[网页打开] 无法获取会话 {sess_key} 的网页链接。")))
                    return
                manual_url = nb_runner.strip_autorun_hash(url)
                self._enqueue_event(("debug_win_url", (sess_key, manual_url)))
                self._enqueue_event(("debug_win_log", (sess_key, "SUCCESS", f"[网页打开] 已在浏览器打开（手动运行模式）: {manual_url}")))
                grabber.open_session_in_browser(manual_url, opener=self._browser_opener, clock=self._clock, log_callback=lambda l, m: self._enqueue_event(("log", (l, m))))

            threading.Thread(target=_resolve_and_open, name=f"colab-dbg-web-{sess_key}", daemon=True).start()

        def _stop_current_run() -> None:
            run_stop_evt.set()
            cur_entry = self._debug_windows.get(sess_key)
            was_running = bool((cur_entry or {}).get("running"))
            if cur_entry and cur_entry.get("post_grab_auto") and self._stop_event is not None:
                self._stop_event.set()
            running_set = set((cur_entry or {}).get("running_cells") or ())
            for idx in running_set:
                ctrl = cell_controls.get(idx)
                if ctrl and not ctrl.get("is_monitor"):
                    try:
                        ctrl["status_lbl"].configure(text="⏹ 正在停止...", bg="#dc2626")
                    except tk.TclError:
                        pass
            self._set_debug_window_status(sess_key, "⏹ 正在停止...", "#dc2626")
            self._append_debug_window_line(
                sess_key,
                "WARN",
                "[操作] 已发送停止信号，正在向远端内核发送中断 (SIGINT) 并中止等待（不会释放 GPU 会话）...",
            )

            _, _, opts = self._resolve_effective_bin()
            interrupt_fn = getattr(ops, "interrupt_session_kernel", None)

            def _interrupt_worker() -> None:
                if self._closing or win_close_evt.is_set():
                    return
                if interrupt_fn is None:
                    ok_int, msg_int = False, "后端远端中断接口 interrupt_session_kernel 未就绪"
                else:
                    try:
                        ok_int, msg_int = interrupt_fn(sess_key, opts, timeout=10.0)
                    except Exception as exc:
                        ok_int, msg_int = False, str(exc)
                if self._closing or win_close_evt.is_set():
                    return
                if ok_int:
                    self._enqueue_event(("debug_win_log", (sess_key, "SUCCESS", f"[远端中断] {msg_int}")))
                elif self._runner is not subprocess.run and (
                    "未找到本地会话代理" in msg_int or "无效" in msg_int
                ):
                    self._enqueue_event(
                        ("debug_win_log", (sess_key, "INFO", f"[远端中断] {msg_int}（已通过本地停止信号中止等待）"))
                    )
                else:
                    self._enqueue_event(("debug_win_log", (sess_key, "WARN", f"[远端中断] {msg_int}")))
                if not was_running:
                    self._enqueue_event(("debug_win_interrupt_done", (sess_key, ok_int, msg_int)))

            threading.Thread(
                target=_interrupt_worker,
                name=f"colab-dbg-int-{sess_key}",
                daemon=True,
            ).start()

        def _on_run_done(res: Any) -> None:
            cur_entry = self._debug_windows.get(sess_key)
            prev_running = set((cur_entry or {}).get("running_cells") or ())
            if cur_entry is not None:
                cur_entry["running"] = False
                cur_entry["post_grab_auto"] = False
                cur_entry["running_cells"] = set()
            ok = bool(getattr(res, "ok", False))
            detail = str(getattr(res, "detail", "") or "")
            source = str(getattr(res, "source", "") or "")
            stopped = (not ok) and (
                "已收到停止信号" in detail
                or "已手动停止" in detail
                or run_stop_evt.is_set()
            )
            is_kernel_busy = (not ok) and (not stopped) and (source == "kernel_busy")
            if ok:
                badge_text, badge_bg = "✅ 完成", "#059669"
            elif stopped:
                badge_text, badge_bg = "⏹ 已停", "#64748b"
            elif is_kernel_busy:
                badge_text, badge_bg = "⚠️ 内核正忙", "#d97706"
            else:
                badge_text, badge_bg = "❌ 失败", "#dc2626"

            for idx, ctrl in cell_controls.items():
                if ctrl.get("is_monitor"):
                    continue
                try:
                    ctrl["action_btn"].configure(
                        text="▶ 运行",
                        state="normal",
                        command=lambda ci=idx: _run_cells([ci]),
                    )
                    if idx in prev_running:
                        ctrl["status_lbl"].configure(text=badge_text, bg=badge_bg)
                except tk.TclError:
                    pass

            try:
                if win.winfo_exists():
                    if ok:
                        cur_pub = (self._session_nb_states.get(sess_key) or {}).get("public_url") or ""
                        self._set_debug_window_status(sess_key, "🟢 服务在线" if cur_pub else "✅ 执行完成", "#059669")
                    elif stopped:
                        self._set_debug_window_status(sess_key, "⏹ 已手动停止", "#64748b")
                    elif is_kernel_busy:
                        self._set_debug_window_status(sess_key, "⚠️ 内核正忙", "#d97706")
                    else:
                        self._set_debug_window_status(sess_key, "❌ 执行失败", "#dc2626")
            except tk.TclError:
                pass

            pending_mon = bool(perf_state.pop("pending_start_after_run", False))
            pending_mon_idx = perf_state.pop("pending_monitor_cell_idx", None)
            if pending_mon and ok and not stopped and not self._closing and not win_close_evt.is_set():
                sec = _read_monitor_interval_sec(pending_mon_idx)
                _sync_interval_ui_from_sec(sec)
                try:
                    right_nb.select(perf_tab)
                except tk.TclError:
                    pass
                start_monitor()

        def _run_cells(cell_indices: list[int] | None = None) -> None:
            entry = self._debug_windows.get(sess_key)
            if entry and entry.get("running"):
                self._append_debug_window_line(sess_key, "WARN", "[提示] 当前会话已有内核任务正在运行，请等待完成或先点击「⏹ 停止当前执行」。")
                return
            if not _save_left_params(silent_if_none=True):
                return

            selected: list[int] | None
            perf_state["pending_start_after_run"] = False
            perf_state.pop("pending_monitor_cell_idx", None)

            if cell_indices is not None:
                req_indices = [int(i) for i in cell_indices]
                mon_indices = [
                    i for i in req_indices
                    if bool((cell_controls.get(i) or {}).get("is_monitor"))
                ]
                exec_indices = [i for i in req_indices if i not in mon_indices]
                if mon_indices:
                    self._append_debug_window_line(
                        sess_key,
                        "INFO",
                        f"[性能监控] 监控单元 {mon_indices} 将通过右侧「📊 实时性能监控面板」原生采集，不注入内核循环。",
                    )
                    if not exec_indices:
                        sec = _read_monitor_interval_sec(mon_indices[0])
                        _sync_interval_ui_from_sec(sec)
                        try:
                            right_nb.select(perf_tab)
                        except tk.TclError:
                            pass
                        start_monitor()
                        return
                    perf_state["pending_start_after_run"] = True
                    perf_state["pending_monitor_cell_idx"] = mon_indices[0]
                selected = exec_indices
            elif cell_check_vars:
                checked_plans = [c for c, v in cell_check_vars if v.get()]
                if not checked_plans:
                    self._append_debug_window_line(sess_key, "WARN", "[提示] 请至少在左侧勾选 1 个要执行的代码单元！")
                    return
                mon_plans = [c for c in checked_plans if bool(getattr(c, "is_monitor_cell", False))]
                exec_plans = [c for c in checked_plans if not bool(getattr(c, "is_monitor_cell", False))]
                if mon_plans:
                    self._append_debug_window_line(
                        sess_key,
                        "INFO",
                        f"[性能监控] 已自动跳过监控单元 {[c.cell_index for c in mon_plans]}（不送入 colab exec 阻塞内核），将改由右侧原生实时监控面板启动。",
                    )
                    if not exec_plans:
                        sec = _read_monitor_interval_sec(mon_plans[0].cell_index)
                        _sync_interval_ui_from_sec(sec)
                        try:
                            right_nb.select(perf_tab)
                        except tk.TclError:
                            pass
                        start_monitor()
                        return
                    perf_state["pending_start_after_run"] = True
                    perf_state["pending_monitor_cell_idx"] = mon_plans[0].cell_index
                selected = [c.cell_index for c in exec_plans]
            else:
                selected = None

            resolved_bin, env, opts = self._resolve_effective_bin()
            if resolved_bin is None:
                perf_state["pending_start_after_run"] = False
                self._append_debug_window_line(sess_key, "ERROR", "[错误] 未找到 colab 可执行文件，请检查 CLI 配置。")
                return
            cfg = self.build_config_from_ui()
            if not cfg_mod._is_finite_number(cfg.auto_run_timeout) or float(cfg.auto_run_timeout) < 0:
                perf_state["pending_start_after_run"] = False
                self._append_debug_window_line(
                    sess_key,
                    "ERROR",
                    "[错误] 无输出超时 (auto_run_timeout) 必须为 >= 0 的有效数字（0 表示不限）。",
                )
                return

            run_stop_evt.clear()
            running_set = set(selected) if selected is not None else set()
            if entry is not None:
                entry["running"] = True
                entry["post_grab_auto"] = False
                entry["running_cells"] = running_set

            for idx, ctrl in cell_controls.items():
                if ctrl.get("is_monitor"):
                    continue
                try:
                    if idx in running_set:
                        ctrl["action_btn"].configure(text="⏹ 停止", state="normal", command=_stop_current_run)
                        ctrl["status_lbl"].configure(text="⚡ 运行中", bg="#d97706")
                    else:
                        ctrl["action_btn"].configure(text="▶ 运行", state="disabled")
                except tk.TclError:
                    pass

            self._active_autorun_session = sess_key
            self._set_debug_window_status(sess_key, "⚡ 内核执行中...", "#d97706")
            self._append_debug_window_line(
                sess_key,
                "INFO",
                f"══════════ [{_format_bjt_clock(self._clock())} BJT] 开始内核直接执行 (单元={selected if selected else '默认'}) ══════════",
            )

            interrupt_if_busy_flag = bool(auto_interrupt_busy_var.get())

            def _exec_worker(interrupt_if_busy_val: bool = interrupt_if_busy_flag) -> None:
                try:
                    run_kwargs: dict[str, Any] = {
                        "notebook_path": cfg.auto_run_notebook_path,
                        "notebook_url": cfg.notebook_url or None,
                        "timeout": cfg.auto_run_timeout,
                        "continue_on_error": cfg.auto_run_continue_on_error,
                        "selected_cells": selected,
                        "clock": self._clock,
                        "runner": self._runner,
                        "log_callback": lambda lvl, ln: self._enqueue_event(("debug_win_log", (sess_key, lvl, ln))),
                        "stop_event": run_stop_evt,
                    }
                    try:
                        sig = inspect.signature(nb_runner.run_notebook_on_session)
                        params = sig.parameters
                        has_var_kw = any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                        )
                        if "interrupt_if_busy" in params or has_var_kw:
                            run_kwargs["interrupt_if_busy"] = interrupt_if_busy_val
                    except (TypeError, ValueError):
                        pass
                    res = nb_runner.run_notebook_on_session(
                        resolved_bin,
                        sess_key,
                        env,
                        opts,
                        **run_kwargs,
                    )
                except Exception as exc:
                    res = nb_runner.NotebookRunResult(
                        ok=False,
                        mode="kernel",
                        source=cfg.auto_run_notebook_path or "notebook",
                        detail=str(exc),
                    )
                self._enqueue_event(("debug_win_done", (sess_key, res)))

            threading.Thread(target=_exec_worker, name=f"colab-dbg-run-{sess_key}", daemon=True).start()

        btn_run_direct.configure(command=lambda: _run_cells(None))
        btn_open_web.configure(command=_open_web_manual)
        btn_stop.configure(command=_stop_current_run)
        btn_save_only.configure(command=lambda: _save_left_params(silent_if_none=False))
        btn_reload.configure(command=_populate_left_panel)

        self._debug_windows[sess_key] = {
            "win": win,
            "status_lbl": status_lbl,
            "log_text": dbg_text,
            "public_url_var": public_url_var,
            "auto_scroll_var": auto_scroll_var,
            "auto_interrupt_busy_var": auto_interrupt_busy_var,
            "session_url": session_url,
            "running": bool(auto_running),
            "post_grab_auto": bool(auto_running),
            "running_cells": set(),
            "line_count": 0,
            "stop_evt": run_stop_evt,
            "trigger_run": lambda: _run_cells(None),
            "trigger_cell_run": _run_cells,
            "on_run_done": _on_run_done,
            "start_monitor": start_monitor,
            "stop_monitor": stop_monitor,
            "apply_perf_metrics": _apply_perf_metrics,
            "perf_state": perf_state,
            "right_nb": right_nb,
            "cell_controls": cell_controls,
            "param_bindings": param_bindings,
            "cell_check_vars": cell_check_vars,
            "sync_idle_controls": _sync_idle_controls,
        }

        def _cleanup_debug_window() -> None:
            win_close_evt.set()
            run_stop_evt.set()
            stop_monitor()
            self._dialog_theme_updaters.pop(dbg_theme_key, None)
            self._debug_windows.pop(sess_key, None)
            if self._active_autorun_session == sess_key:
                self._active_autorun_session = None

        def _on_close() -> None:
            _cleanup_debug_window()
            try:
                win.destroy()
            except tk.TclError:
                pass

        def _on_destroy(event: tk.Event[Any]) -> None:
            if event.widget is win:
                _cleanup_debug_window()

        win.protocol("WM_DELETE_WINDOW", _on_close)
        win.bind("<Destroy>", _on_destroy, add="+")
        _populate_left_panel()

        # 恢复该会话持久化的历史输出（重启软件后立即可见上次运行结果与公网链接）
        saved_logs = saved_st.get("logs") or []
        if saved_logs and not start_immediately:
            self._append_debug_window_line(
                sess_key,
                "INFO",
                f"─── 已恢复会话 {sess_key} 的最近记录 ({len(saved_logs)} 行，更新于 {saved_st.get('updated_at') or '-'}) ───",
                replay=True,
            )
            for item in saved_logs[-120:]:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    self._append_debug_window_line(
                        sess_key, str(item[0]), str(item[1]), replay=True
                    )

        if auto_running:
            self._append_debug_window_line(
                sess_key,
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 🎉 抢卡成功！已自动绑定会话 {sess_key}，正在接收实时内核执行日志...",
            )
            self._append_debug_window_line(
                sess_key,
                "INFO",
                "[提示] 如需修改参数重新调试，可在左侧修改后点「▶ 运行勾选单元」；或点「🌐 打开笔记手动运行」进入 Colab 网页端。",
            )
        elif not start_immediately:
            if not saved_logs:
                self._append_debug_window_line(
                    sess_key,
                    "INFO",
                    f"[{_format_bjt_clock(self._clock())} BJT] 已打开会话 {sess_key} 的笔记控制台，正在自动探活远端实时状态...",
                )
            if self._runner is subprocess.run:
                self._schedule_after(120, lambda: self._trigger_remote_notebook_probe(sess_key, quiet=False))

        if start_immediately:
            self._schedule_after(80, lambda: _run_cells(None))
        return win

    def view_selected_notebook_status_action(self) -> bool:
        """Inspect and view the selected session's notebook execution/service status without re-running."""
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在列表中选择一个活跃会话。",
            )
            return False

        if self.show_popups:
            existing = self._debug_windows.get(session.name)
            if existing is not None:
                old_win = existing.get("win")
                try:
                    if old_win is not None and old_win.winfo_exists():
                        old_win.deiconify()
                        old_win.lift()
                        old_win.focus_force()
                        self._trigger_remote_notebook_probe(session.name, quiet=False)
                        return True
                except tk.TclError:
                    pass
            self.open_kernel_debug_window(
                session.name, session_obj=session, start_immediately=False
            )
            return True

        cached = self._session_nb_states.get(session.name) or {}
        summary_parts = [f"状态={cached.get('status_text') or '⚪ 尚未探测'}"]
        if cached.get("preset_id"):
            summary_parts.append(f"模板={cached['preset_id']}")
        if cached.get("gpu"):
            summary_parts.append(f"GPU={cached['gpu']}")
        if cached.get("public_url"):
            summary_parts.append("外部公网API=已就绪(未写入明文)")
        self.append_log(
            "INFO",
            f"[{_format_bjt_clock(self._clock())} BJT] [只读查看] 会话 {session.name} 当前缓存："
            + " | ".join(summary_parts),
        )
        self.probe_selected_notebook_state_action(quiet=False)
        return True

    def run_selected_notebook_action(self) -> bool:
        """Run the configured notebook/script on the selected session via `nb_runner`."""
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在列表中选择一个活跃会话。",
            )
            return False

        cfg = self.build_config_from_ui()
        mode = cfg.auto_run_mode
        if mode in ("kernel", "both") and (
            not cfg_mod._is_finite_number(cfg.auto_run_timeout)
            or float(cfg.auto_run_timeout) < 0
        ):
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] [AutoRun] 无输出超时 (auto_run_timeout) 必须为 >= 0 的有效数字（0 表示不限）。",
            )
            return False
        drive_target_url, drive_target_id = nb_runner.resolve_effective_drive_target(
            cfg.auto_run_notebook_path, cfg.notebook_url
        )
        is_drive_kernel_fallback = mode in ("kernel", "both") and bool(drive_target_id)
        if (
            mode == "kernel"
            and not is_drive_kernel_fallback
            and bool(self.auto_run_debug_window_var.get())
            and self.show_popups
        ):
            self.open_kernel_debug_window(
                session.name, session_obj=session, start_immediately=True
            )
            return True
        resolved_bin, env, opts = self._resolve_effective_bin()
        if mode in ("kernel", "both") and not is_drive_kernel_fallback and resolved_bin is None:
            raw_bin = self.colab_bin_var.get().strip() or "colab"
            err_msg = ssh_helper.append_remediation(
                f"未找到可执行文件 '{raw_bin}'。",
                context="run_notebook",
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return False

        def _task() -> None:
            if mode == "browser_script" or is_drive_kernel_fallback:
                try:
                    raw_url = self._resolve_session_url(
                        session,
                        resolved_bin,
                        env,
                        opts,
                        cfg.notebook_url or drive_target_url or None,
                        colab_authuser=cfg.colab_authuser,
                    )
                    autorun_url = nb_runner.append_autorun_hash(raw_url) if raw_url else None
                    event_payload = (
                        (session.name, autorun_url, "", "drive_kernel_fallback")
                        if is_drive_kernel_fallback
                        else (session.name, autorun_url, "")
                    )
                    self._enqueue_event(("run_notebook_browser_result", event_payload))
                except Exception as exc:
                    self._enqueue_event(
                        ("run_notebook_browser_result", (session.name, None, str(exc)))
                    )
                return

            autorun_url: str | None = None
            if mode == "both":
                try:
                    raw_url = self._resolve_session_url(
                        session,
                        resolved_bin,
                        env,
                        opts,
                        cfg.notebook_url or None,
                        colab_authuser=cfg.colab_authuser,
                    )
                    if raw_url:
                        autorun_url = nb_runner.append_autorun_hash(raw_url)
                except Exception:
                    autorun_url = None

            assert resolved_bin is not None
            try:
                res = nb_runner.run_notebook_on_session(
                    resolved_bin,
                    session.name,
                    env,
                    opts,
                    notebook_path=cfg.auto_run_notebook_path,
                    notebook_url=cfg.notebook_url or None,
                    timeout=cfg.auto_run_timeout,
                    continue_on_error=cfg.auto_run_continue_on_error,
                    clock=self._clock,
                    runner=self._runner,
                    log_callback=lambda lvl, line: self._enqueue_event(("log", (lvl, line))),
                    stop_event=self._op_stop_event,
                )
            except Exception as exc:
                res = nb_runner.NotebookRunResult(
                    ok=False,
                    mode=mode,
                    source=cfg.auto_run_notebook_path or cfg.notebook_url or "notebook",
                    detail=str(exc),
                )
            self._enqueue_event(
                ("run_notebook_result", (session.name, res, mode, autorun_url))
            )

        is_kernel_task = mode in ("kernel", "both") and not is_drive_kernel_fallback
        if is_kernel_task:
            self._active_autorun_session = session.name
        started = self._run_io_task(
            _task, name="colab-run-notebook", task_key="run_selected_notebook_action"
        )
        if not started and is_kernel_task and self._active_autorun_session == session.name:
            self._active_autorun_session = None
        return started

    def stop_selected_session(self) -> None:
        """Stop/release the selected Colab session with optional server-side verification."""
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在列表中选择要释放的会话。",
            )
            return

        target = (
            session.name
            if session.name and session.name != "?"
            else f"[?] {session.endpoint}"
        )
        if self.confirm_before_stop_session_var.get() and self.show_popups:
            confirmed = messagebox.askyesno(
                "确认释放会话",
                f"确定释放会话 {target} ({session.hardware}) 吗？释放后当前运行环境将立即销毁。",
                parent=self.root,
            )
            if not confirmed:
                return

        resolved_bin, env, opts = self._resolve_effective_bin()
        if resolved_bin is None:
            raw_bin = self.colab_bin_var.get().strip() or "colab"
            err_msg = ssh_helper.append_remediation(
                f"未找到可执行文件 '{raw_bin}'。"
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return

        verify_on_server = bool(self.verify_stop_on_server_var.get())
        allow_orphan = bool(self.allow_orphan_unassign_var.get())

        def _task() -> None:
            ok, detail = ops.verified_stop_session(
                resolved_bin,
                session_name=session.name,
                endpoint=session.endpoint,
                env=env,
                global_opts=opts,
                verify_on_server=verify_on_server,
                allow_orphan_unassign=allow_orphan,
                runner=self._runner,
                unassign_fn=self._unassign_fn,
            )
            self._enqueue_event(
                ("stop_session_result", (target, ok, detail, session.name))
            )

        self._run_io_task(_task, name="colab-stop-session")

    def probe_selected_session(self) -> bool:
        """Probe selected session status and SSH/exec connectivity via `ops.probe_session_health`."""
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在列表中选择一个活跃会话。",
            )
            return False

        resolved_bin, env, opts = self._resolve_effective_bin()
        if resolved_bin is None:
            raw_bin = self.colab_bin_var.get().strip() or "colab"
            err_msg = ssh_helper.append_remediation(
                f"未找到可执行文件 '{raw_bin}'。",
                context="probe",
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return False

        def _task() -> None:
            res = ops.probe_session_health(
                resolved_bin,
                session.name,
                env,
                opts,
                runner=self._runner,
                stop_event=self._op_stop_event,
            )
            self._enqueue_event(("probe_result", res))

        return self._run_io_task(
            _task, name="colab-probe-session", task_key="probe_selected_session"
        )

    def query_selected_telemetry(self) -> bool:
        """Query live GPU metrics from selected session via `ops.query_gpu_telemetry`."""
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在列表中选择一个活跃会话。",
            )
            return False

        resolved_bin, env, opts = self._resolve_effective_bin()
        if resolved_bin is None:
            raw_bin = self.colab_bin_var.get().strip() or "colab"
            err_msg = ssh_helper.append_remediation(
                f"未找到可执行文件 '{raw_bin}'。",
                context="telemetry",
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return False

        def _task() -> None:
            ok, sample, detail = ops.query_gpu_telemetry(
                resolved_bin,
                session.name,
                env,
                opts,
                clock=self._clock,
                runner=self._runner,
                stop_event=self._op_stop_event,
            )
            self._enqueue_event(
                ("telemetry_result", (session.name, ok, sample, detail))
            )

        return self._run_io_task(
            _task, name="colab-gpu-telemetry", task_key="query_selected_telemetry"
        )

    def restart_selected_kernel(self) -> bool:
        """Restart the remote Jupyter kernel for the selected session."""
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在列表中选择一个活跃会话。",
            )
            return False

        if not session.name or session.name == "?":
            err_msg = ssh_helper.append_remediation(
                "孤儿会话 ([?]) 没有本地会话名称，无法重启内核。",
                context="restart_kernel",
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return False

        if self.show_popups:
            confirmed = messagebox.askyesno(
                "确认重启内核",
                f"确定重启会话 {session.name} ({session.hardware}) 的 Jupyter 内核吗？当前内存状态将重置。",
                parent=self.root,
            )
            if not confirmed:
                return False

        resolved_bin, env, opts = self._resolve_effective_bin()
        if resolved_bin is None:
            raw_bin = self.colab_bin_var.get().strip() or "colab"
            err_msg = ssh_helper.append_remediation(
                f"未找到可执行文件 '{raw_bin}'。",
                context="restart_kernel",
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return False

        def _task() -> None:
            ok, detail = ops.restart_session_kernel(
                resolved_bin,
                session.name,
                env,
                opts,
                runner=self._runner,
                stop_event=self._op_stop_event,
            )
            self._enqueue_event(
                ("restart_kernel_result", (session.name, ok, detail))
            )

        return self._run_io_task(
            _task, name="colab-restart-kernel", task_key="restart_selected_kernel"
        )

    def create_cpu_session_action(self) -> bool:
        """Create a new CPU runtime session via `ops.create_cpu_session`."""
        resolved_bin, env, opts = self._resolve_effective_bin()
        if resolved_bin is None:
            raw_bin = self.colab_bin_var.get().strip() or "colab"
            err_msg = ssh_helper.append_remediation(
                f"未找到可执行文件 '{raw_bin}'。",
                context="create_cpu",
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return False

        cfg = self.build_config_from_ui()
        cpu_name = (
            f"{cfg.session_prefix}-cpu-{self._clock().astimezone(grabber.BJT).strftime('%H%M%S')}"
            if cfg.session_prefix
            else None
        )
        high_mem = cfg.high_mem

        def _task() -> None:
            ok, sess_name, detail = ops.create_cpu_session(
                resolved_bin,
                env,
                opts,
                session_name=cpu_name,
                high_mem=high_mem,
                runner=self._runner,
                stop_event=self._op_stop_event,
            )
            self._enqueue_event(("create_cpu_result", (ok, sess_name, detail)))

        return self._run_io_task(
            _task, name="colab-create-cpu", task_key="create_cpu_session_action"
        )

    def refresh_usage(self) -> None:
        """Query account compute-unit usage via `colab usage`."""
        resolved_bin, env, opts = self._resolve_effective_bin()
        if resolved_bin is None:
            raw_bin = self.colab_bin_var.get().strip() or "colab"
            err_msg = ssh_helper.append_remediation(
                f"未找到可执行文件 '{raw_bin}'。"
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return

        def _task() -> None:
            ok, text = grabber.fetch_usage_info(
                resolved_bin,
                env,
                opts,
                runner=self._runner,
                stop_event=self._op_stop_event,
            )
            self._enqueue_event(("usage_result", (ok, text)))

        self._run_io_task(_task, name="colab-usage", task_key="refresh_usage")

    def _launch_windows_colab_terminal(
        self,
        window_title: str,
        subcommand_args: list[str],
        *,
        manual_hint_prefix: str,
        ready_log: str,
        fail_prefix: str,
        use_ssh_wrapper: bool = False,
        popen_fn: Callable[..., Any] | None = None,
    ) -> bool:
        raw_bin = self.colab_bin_var.get().strip() or "colab"
        colab_cmd = _APP_DIR / "colab.cmd"
        if raw_bin == "colab" and colab_cmd.is_file():
            exe = str(colab_cmd)
        else:
            resolved = grabber.resolve_colab_bin(raw_bin)
            if resolved is None:
                err_msg = ssh_helper.append_remediation(
                    f"未找到可执行文件 '{raw_bin}'。"
                )
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
                )
                return False
            exe = resolved

        auth_val = AUTH_LABEL_TO_VALUE.get(self.auth_mode_label_var.get(), "")
        cfg_val = self.cli_config_path_var.get().strip()
        opts = grabber.GlobalCliOptions(auth=auth_val or None, config=cfg_val or None)
        if use_ssh_wrapper:
            cmd_parts = ssh_helper.build_ssh_wrapper_cmd(exe, subcommand_args, opts)
        else:
            cmd_parts = grabber.build_colab_cmd(exe, subcommand_args, opts)

        if sys.platform != "win32":
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] {manual_hint_prefix}{subprocess.list2cmdline(cmd_parts)}",
            )
            return True

        inner = subprocess.list2cmdline(cmd_parts)
        launcher = subprocess.Popen if popen_fn is None else popen_fn
        try:
            launcher(
                [
                    "cmd.exe",
                    "/c",
                    "start",
                    window_title,
                    "cmd.exe",
                    "/k",
                    f"call {inner}",
                ]
            )
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] {ready_log}",
            )
            return True
        except OSError as exc:
            err_msg = ssh_helper.append_remediation(f"{fail_prefix}{exc}", str(exc))
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return False

    def launch_oauth_login(self) -> None:
        """Launch `colab.cmd sessions` in a separate interactive console on Windows."""
        self._launch_windows_colab_terminal(
            "Colab OAuth Login",
            ["sessions"],
            manual_hint_prefix="请在终端手动执行登录：",
            ready_log="已打开独立终端执行 OAuth 登录，完成后请点击“刷新会话”。",
            fail_prefix="启动 OAuth 登录窗口失败：",
        )

    def launch_ssh_terminal(
        self,
        *,
        ssh_dir: Path | str | None = None,
        which_fn: Callable[[str], str | None] = shutil.which,
        popen_fn: Callable[..., Any] | None = None,
    ) -> bool:
        """Launch a patched interactive `colab ssh -s <session>` terminal window."""
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在列表中选择一个活跃会话。",
            )
            return False
        if not session.name or session.name == "?":
            err_msg = ssh_helper.append_remediation(
                "孤儿会话 ([?]) 没有本地会话名称，无法直接启动 SSH 终端。",
                context="probe",
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return False

        st = ssh_helper.check_ssh_prerequisites(ssh_dir=ssh_dir, which_fn=which_fn)
        if not st.ready:
            detail = (
                f"无法启动 SSH 终端：{st.summary} | 解决办法：{st.remediation}"
                if st.remediation
                else f"无法启动 SSH 终端：{st.summary}"
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {detail}",
            )
            return False

        return self._launch_windows_colab_terminal(
            f"Colab SSH - {session.name}",
            ["ssh", "-s", session.name],
            manual_hint_prefix="请在终端手动连接 SSH：",
            ready_log=f"已打开独立 SSH 终端连接会话 {session.name}（已启用 HTTP 403 Origin 补丁）。",
            fail_prefix="启动 SSH 终端窗口失败：",
            use_ssh_wrapper=True,
            popen_fn=popen_fn,
        )

    def start_keep_alive(
        self,
        session_name: str,
        *,
        interval_minutes: float | None = None,
        initial_delay_sec: float = 0.0,
    ) -> bool:
        """Start background keep-alive heartbeat loop for `session_name`."""
        if self._closing:
            return False
        target = session_name.strip() if isinstance(session_name, str) else ""
        if not target or target == "?":
            err_msg = ssh_helper.append_remediation(
                "会话名无效（孤儿会话 [?] 不支持保活心跳）。",
                context="keep_alive",
            )
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return False

        resolved_bin, env, opts = self._resolve_effective_bin()
        if resolved_bin is None:
            raw_bin = self.colab_bin_var.get().strip() or "colab"
            err_msg = ssh_helper.append_remediation(
                f"未找到可执行文件 '{raw_bin}'。",
                context="keep_alive",
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return False

        self.stop_keep_alive(silent=True)

        known_hw = self._session_hardware.get(target, "")
        if not known_hw:
            for item in self._sessions:
                if item.name == target:
                    known_hw = self._effective_session_hardware(item)
                    break
        self._record_session_observation(target, known_hw)

        cfg = self.build_config_from_ui()
        effective_interval = (
            float(interval_minutes)
            if interval_minutes is not None
            else max(1.0, cfg.keep_alive_interval_min)
        )
        stop_evt = threading.Event()
        self._keep_alive_stop_event = stop_evt
        self._keep_alive_session = target
        self._keep_alive_status_text = f"保活运行中 ({target})"
        try:
            self.keep_alive_btn.configure(text="停止保活")
        except tk.TclError:
            pass
        self._refresh_monitor_status_label()

        def _worker() -> None:
            try:
                ops.run_keep_alive_loop(
                    resolved_bin,
                    target,
                    env,
                    opts,
                    interval_minutes=effective_interval,
                    initial_delay_sec=max(0.0, float(initial_delay_sec)),
                    clock=self._clock,
                    runner=self._runner,
                    stop_event=stop_evt,
                    log_callback=lambda lvl, line: self._enqueue_event(
                        ("log", (lvl, line))
                    ),
                    status_callback=lambda payload: self._enqueue_event(
                        ("keep_alive_status", payload)
                    ),
                    alert_callback=lambda msg: self._enqueue_event(
                        ("keep_alive_alert", (target, msg))
                    ),
                )
            except Exception as exc:
                err_msg = ssh_helper.append_remediation(
                    f"保活心跳线程异常：{exc}", str(exc), context="keep_alive"
                )
                self._enqueue_event(
                    (
                        "log",
                        (
                            "ERROR",
                            f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
                        ),
                    )
                )
            finally:
                self._enqueue_event(("keep_alive_finished", (target, stop_evt)))

        self._keep_alive_thread = threading.Thread(
            target=_worker, name=f"colab-keep-alive-{target}", daemon=True
        )
        self._keep_alive_thread.start()
        return True

    def stop_keep_alive(self, *, silent: bool = False) -> None:
        """Stop the active keep-alive heartbeat worker if running."""
        if self._keep_alive_stop_event is not None:
            self._keep_alive_stop_event.set()
        self._keep_alive_stop_event = None
        self._keep_alive_session = None
        self._keep_alive_status_text = "保活未开启"
        try:
            self.keep_alive_btn.configure(text="保活心跳")
        except tk.TclError:
            pass
        self._refresh_monitor_status_label()
        if not silent:
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 已停止保活心跳监护。",
            )

    def toggle_keep_alive_for_selected(self) -> bool:
        """Toggle keep-alive heartbeat on/off for the selected session."""
        if self._keep_alive_stop_event is not None:
            self.stop_keep_alive()
            return False
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在列表中选择要开启保活心跳的会话。",
            )
            return False
        return self.start_keep_alive(session.name)

    def start_idle_guard(
        self,
        session_name: str,
        *,
        endpoint: str | None = None,
        hardware: str = "",
        initial_delay_sec: float = 0.0,
    ) -> bool:
        """Start background idle-guard telemetry monitor for `session_name`."""
        if self._closing:
            return False
        target = session_name.strip() if isinstance(session_name, str) else ""
        if not target or target == "?":
            err_msg = ssh_helper.append_remediation(
                "会话名无效（孤儿会话 [?] 不支持防空烧监护）。",
                context="idle_guard",
            )
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return False

        resolved_bin, env, opts = self._resolve_effective_bin()
        if resolved_bin is None:
            raw_bin = self.colab_bin_var.get().strip() or "colab"
            err_msg = ssh_helper.append_remediation(
                f"未找到可执行文件 '{raw_bin}'。",
                context="idle_guard",
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return False

        self.stop_idle_guard(silent=True)

        self._record_session_observation(target, hardware)

        cfg = self.build_config_from_ui()
        stop_evt = threading.Event()
        self._idle_guard_stop_event = stop_evt
        self._idle_guard_session = target
        self._idle_guard_status_text = f"防空烧监护中 ({target})"
        try:
            self.idle_guard_btn.configure(text="停止防空烧")
        except tk.TclError:
            pass
        self._refresh_monitor_status_label()

        def _worker() -> None:
            try:
                ops.run_idle_guard_loop(
                    resolved_bin,
                    target,
                    env,
                    opts,
                    endpoint=endpoint,
                    hardware=hardware,
                    poll_interval_sec=max(5.0, cfg.idle_poll_interval_sec),
                    gpu_min_util_pct=cfg.idle_gpu_util_pct,
                    power_watts_threshold=cfg.idle_power_watts,
                    alert_after_minutes=cfg.idle_alert_minutes,
                    stop_after_minutes=cfg.idle_stop_minutes,
                    auto_stop=cfg.idle_auto_stop,
                    verify_stop_on_server=cfg.verify_stop_on_server,
                    allow_orphan_unassign=cfg.allow_orphan_unassign,
                    initial_delay_sec=max(0.0, float(initial_delay_sec)),
                    clock=self._clock,
                    runner=self._runner,
                    unassign_fn=self._unassign_fn,
                    stop_event=stop_evt,
                    log_callback=lambda lvl, line: self._enqueue_event(
                        ("log", (lvl, line))
                    ),
                    status_callback=lambda payload: self._enqueue_event(
                        ("idle_guard_status", payload)
                    ),
                    alert_callback=lambda decision, sample: self._enqueue_event(
                        ("idle_guard_alert", (target, decision, sample))
                    ),
                )
            except Exception as exc:
                err_msg = ssh_helper.append_remediation(
                    f"防空烧监护线程异常：{exc}", str(exc), context="idle_guard"
                )
                self._enqueue_event(
                    (
                        "log",
                        (
                            "ERROR",
                            f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
                        ),
                    )
                )
            finally:
                self._enqueue_event(("idle_guard_finished", (target, stop_evt)))

        self._idle_guard_thread = threading.Thread(
            target=_worker, name=f"colab-idle-guard-{target}", daemon=True
        )
        self._idle_guard_thread.start()
        return True

    def stop_idle_guard(self, *, silent: bool = False) -> None:
        """Stop the active idle-guard worker if running."""
        if self._idle_guard_stop_event is not None:
            self._idle_guard_stop_event.set()
        self._idle_guard_stop_event = None
        self._idle_guard_session = None
        self._idle_guard_status_text = "防空烧未开启"
        try:
            self.idle_guard_btn.configure(text="防空烧")
        except tk.TclError:
            pass
        self._refresh_monitor_status_label()
        if not silent:
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 已停止算力防空烧监护。",
            )

    def toggle_idle_guard_for_selected(self) -> bool:
        """Toggle idle-guard monitor on/off for the selected session."""
        if self._idle_guard_stop_event is not None:
            self.stop_idle_guard()
            return False
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在列表中选择要开启防空烧监护的会话。",
            )
            return False
        return self.start_idle_guard(
            session.name, endpoint=session.endpoint, hardware=session.hardware
        )

    def _trigger_auto_regrab(self) -> None:
        self._auto_regrab_after_id = None
        if self._closing or self._is_grabbing:
            return
        if not bool(self.auto_regrab_on_disconnect_var.get()):
            return
        self.start_grabbing(dry_run=False)

    def open_file_manager_dialog(
        self, *, initial_dir: str = "/content"
    ) -> tk.Toplevel | None:
        """Open a non-modal themed remote file manager dialog for the selected session."""
        if self._closing:
            return None
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在列表中选择一个活跃会话。",
            )
            return None
        if not session.name or session.name == "?":
            err_msg = ssh_helper.append_remediation(
                "孤儿会话 ([?]) 没有本地会话名称，无法打开远程文件传输管理器。",
                context="probe",
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return None

        resolved_bin, _env, _opts = self._resolve_effective_bin()
        if resolved_bin is None:
            raw_bin = self.colab_bin_var.get().strip() or "colab"
            err_msg = ssh_helper.append_remediation(
                f"未找到可执行文件 '{raw_bin}'。"
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return None

        palette = THEMES[self.current_theme]
        win = tk.Toplevel(self.root)
        self._register_dialog(win)
        win.title(f"远程文件传输 - {session.name} ({session.hardware or '-'})")
        win.configure(bg=palette["surface"])
        win.minsize(560, 380)
        win.geometry("660x440")

        self._next_file_dialog_id += 1
        dlg_id = self._next_file_dialog_id
        session_name = session.name

        path_var = tk.StringVar(master=win, value=initial_dir or "/content")
        status_var = tk.StringVar(
            master=win, value=f"正在读取 {session_name}:{path_var.get()}..."
        )

        frame = ttk.Frame(win, style="Surface.TFrame", padding=(12, 10))
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)

        top_info = ttk.Frame(frame, style="Surface.TFrame")
        top_info.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(
            top_info,
            text=f"会话: {session.name} ({session.hardware or '-'})",
            style="CardTitle.TLabel",
        ).pack(side="left")
        ttk.Label(
            top_info,
            text=f"Endpoint: {session.endpoint or '-'}",
            style="Muted.TLabel",
        ).pack(side="right")

        nav_row = ttk.Frame(frame, style="Surface.TFrame")
        nav_row.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        nav_row.columnconfigure(1, weight=1)
        ttk.Label(nav_row, text="远程路径:", style="Surface.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 6)
        )
        path_entry = ttk.Entry(nav_row, textvariable=path_var)
        path_entry.grid(row=0, column=1, sticky="ew", padx=(0, 6))

        tree_wrap = ttk.Frame(frame, style="Surface.TFrame")
        tree_wrap.grid(row=2, column=0, sticky="nsew", pady=(0, 6))
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)

        tree = ttk.Treeview(
            tree_wrap,
            columns=("name", "kind", "remote_path"),
            show="headings",
            selectmode="browse",
        )
        tree.heading("name", text="名称", anchor="w")
        tree.heading("kind", text="类型", anchor="center")
        tree.heading("remote_path", text="远程路径", anchor="w")
        tree.column("name", width=220, minwidth=120, stretch=True)
        tree.column("kind", width=65, minwidth=55, anchor="center", stretch=False)
        tree.column("remote_path", width=260, minwidth=140, stretch=True)
        tree.tag_configure(
            "even", background=palette["tree_row_even"], foreground=palette["fg"]
        )
        tree.tag_configure(
            "odd", background=palette["tree_row_odd"], foreground=palette["fg"]
        )

        v_scroll = ttk.Scrollbar(tree_wrap, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=v_scroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        v_scroll.grid(row=0, column=1, sticky="ns")

        ttk.Label(
            frame,
            textvariable=status_var,
            style="Muted.TLabel",
            wraplength=620,
            justify="left",
        ).grid(row=3, column=0, sticky="ew", pady=(0, 6))

        btn_row = ttk.Frame(frame, style="Surface.TFrame")
        btn_row.grid(row=4, column=0, sticky="ew")

        dlg_state: dict[str, Any] = {
            "win": win,
            "tree": tree,
            "path_var": path_var,
            "status_var": status_var,
            "entries": [],
            "session_name": session_name,
            "refresh_fn": None,
        }
        self._file_dialogs[dlg_id] = dlg_state

        def _update_theme(pal: dict[str, Any]) -> None:
            if not win.winfo_exists():
                return
            win.configure(bg=pal["surface"])
            tree.tag_configure(
                "even", background=pal["tree_row_even"], foreground=pal["fg"]
            )
            tree.tag_configure(
                "odd", background=pal["tree_row_odd"], foreground=pal["fg"]
            )

        self._dialog_theme_updaters[dlg_id] = _update_theme

        def _on_destroy(event: tk.Event[Any]) -> None:
            if event.widget is win:
                self._file_dialogs.pop(dlg_id, None)
                self._dialog_theme_updaters.pop(dlg_id, None)

        win.bind("<Destroy>", _on_destroy, add="+")

        def _refresh_dir() -> None:
            if self._closing:
                return
            try:
                if not win.winfo_exists():
                    return
                target_dir = path_var.get().strip() or "/content"
                path_var.set(target_dir)
                status_var.set(f"正在读取 {session_name}:{target_dir}...")
            except tk.TclError:
                return

            cur_bin, cur_env, cur_opts = self._resolve_effective_bin()
            if cur_bin is None:
                raw_bin = self.colab_bin_var.get().strip() or "colab"
                err_msg = ssh_helper.append_remediation(
                    f"未找到可执行文件 '{raw_bin}'。"
                )
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
                )
                try:
                    if win.winfo_exists():
                        status_var.set(err_msg)
                except tk.TclError:
                    pass
                return

            def _task() -> None:
                try:
                    ok, entries, detail = ops.list_remote_files(
                        cur_bin,
                        session_name,
                        cur_env,
                        cur_opts,
                        remote_path=target_dir,
                        runner=self._runner,
                        stop_event=self._op_stop_event,
                    )
                except Exception as exc:
                    ok, entries, detail = False, [], str(exc)
                self._enqueue_event(
                    (
                        "file_mgr_result",
                        (dlg_id, "list", (session_name, target_dir, ok, entries, detail)),
                    )
                )

            self._run_io_task(
                _task, name="colab-file-list", task_key=f"file_mgr_list_{dlg_id}"
            )

        dlg_state["refresh_fn"] = _refresh_dir

        def _go_parent() -> None:
            try:
                if not win.winfo_exists():
                    return
                path_var.set(_parent_remote_path(path_var.get()))
            except tk.TclError:
                return
            _refresh_dir()

        def _get_selected_entry() -> ops.RemoteFileEntry | None:
            try:
                sel = tree.selection()
            except tk.TclError:
                return None
            if not sel:
                return None
            try:
                idx = int(sel[0])
            except ValueError:
                return None
            entries = dlg_state.get("entries") or []
            if 0 <= idx < len(entries):
                return entries[idx]
            return None

        def _on_tree_double_click(_event: tk.Event[Any]) -> None:
            entry = _get_selected_entry()
            if entry is not None and entry.is_dir:
                try:
                    cur_dir = path_var.get().strip() or "/content"
                    next_dir = entry.remote_path or _join_remote_path(cur_dir, entry.name)
                    path_var.set(next_dir)
                except tk.TclError:
                    return
                _refresh_dir()

        def _upload_file() -> None:
            if self._closing:
                return
            try:
                if not win.winfo_exists():
                    return
                local_path = filedialog.askopenfilename(
                    parent=win,
                    title=f"上传本地文件到 {session_name}",
                )
            except tk.TclError:
                return
            if not local_path:
                return
            try:
                cur_dir = path_var.get().strip() or "/content"
                remote_target = _join_remote_path(cur_dir, Path(local_path).name)
                status_var.set(f"正在上传 {Path(local_path).name}...")
            except tk.TclError:
                return

            cur_bin, cur_env, cur_opts = self._resolve_effective_bin()
            if cur_bin is None:
                raw_bin = self.colab_bin_var.get().strip() or "colab"
                err_msg = ssh_helper.append_remediation(
                    f"未找到可执行文件 '{raw_bin}'。"
                )
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
                )
                return

            def _task() -> None:
                try:
                    ok, detail = ops.upload_remote_file(
                        cur_bin,
                        session_name,
                        local_path,
                        remote_target,
                        cur_env,
                        cur_opts,
                        runner=self._runner,
                        stop_event=self._op_stop_event,
                    )
                except Exception as exc:
                    ok, detail = False, str(exc)
                self._enqueue_event(
                    (
                        "file_mgr_result",
                        (
                            dlg_id,
                            "upload",
                            (session_name, local_path, remote_target, ok, detail),
                        ),
                    )
                )

            self._run_io_task(
                _task, name="colab-file-upload", task_key=f"file_mgr_upload_{dlg_id}"
            )

        def _download_selected() -> None:
            if self._closing:
                return
            entry = _get_selected_entry()
            if entry is None:
                msg = "请先在列表中选择要下载的远程文件。"
                self.append_log(
                    "WARN",
                    f"[{_format_bjt_clock(self._clock())} BJT] {msg}",
                )
                try:
                    if win.winfo_exists():
                        status_var.set(msg)
                except tk.TclError:
                    pass
                return
            if entry.is_dir:
                msg = "暂不支持直接下载目录，请双击进入目录后选择具体文件。"
                self.append_log(
                    "WARN",
                    f"[{_format_bjt_clock(self._clock())} BJT] {msg}",
                )
                try:
                    if win.winfo_exists():
                        status_var.set(msg)
                except tk.TclError:
                    pass
                return

            try:
                if not win.winfo_exists():
                    return
                local_path = filedialog.asksaveasfilename(
                    parent=win,
                    title=f"下载远程文件 {entry.name}",
                    initialfile=entry.name,
                )
            except tk.TclError:
                return
            if not local_path:
                return
            try:
                cur_dir = path_var.get().strip() or "/content"
                remote_src = entry.remote_path or _join_remote_path(cur_dir, entry.name)
                status_var.set(f"正在下载 {entry.name}...")
            except tk.TclError:
                return

            cur_bin, cur_env, cur_opts = self._resolve_effective_bin()
            if cur_bin is None:
                raw_bin = self.colab_bin_var.get().strip() or "colab"
                err_msg = ssh_helper.append_remediation(
                    f"未找到可执行文件 '{raw_bin}'。"
                )
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
                )
                return

            def _task() -> None:
                try:
                    ok, detail = ops.download_remote_file(
                        cur_bin,
                        session_name,
                        remote_src,
                        local_path,
                        cur_env,
                        cur_opts,
                        runner=self._runner,
                        stop_event=self._op_stop_event,
                    )
                except Exception as exc:
                    ok, detail = False, str(exc)
                self._enqueue_event(
                    (
                        "file_mgr_result",
                        (
                            dlg_id,
                            "download",
                            (session_name, remote_src, local_path, ok, detail),
                        ),
                    )
                )

            self._run_io_task(
                _task,
                name="colab-file-download",
                task_key=f"file_mgr_download_{dlg_id}",
            )

        def _remove_selected() -> None:
            if self._closing:
                return
            entry = _get_selected_entry()
            if entry is None:
                msg = "请先在列表中选择要删除的远程文件或目录。"
                self.append_log(
                    "WARN",
                    f"[{_format_bjt_clock(self._clock())} BJT] {msg}",
                )
                try:
                    if win.winfo_exists():
                        status_var.set(msg)
                except tk.TclError:
                    pass
                return
            try:
                cur_dir = path_var.get().strip() or "/content"
                remote_target = entry.remote_path or _join_remote_path(cur_dir, entry.name)
            except tk.TclError:
                return

            if self.show_popups:
                kind_txt = "目录" if entry.is_dir else "文件"
                confirmed = messagebox.askyesno(
                    "确认删除远程文件",
                    f"确定删除会话 {session_name} 中的远程{kind_txt} {remote_target} 吗？删除后不可恢复。",
                    parent=win,
                )
                if not confirmed:
                    return

            cur_bin, cur_env, cur_opts = self._resolve_effective_bin()
            if cur_bin is None:
                raw_bin = self.colab_bin_var.get().strip() or "colab"
                err_msg = ssh_helper.append_remediation(
                    f"未找到可执行文件 '{raw_bin}'。"
                )
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
                )
                return

            try:
                if win.winfo_exists():
                    status_var.set(f"正在删除 {entry.name}...")
            except tk.TclError:
                return

            def _task() -> None:
                try:
                    ok, detail = ops.remove_remote_file(
                        cur_bin,
                        session_name,
                        remote_target,
                        cur_env,
                        cur_opts,
                        runner=self._runner,
                        stop_event=self._op_stop_event,
                    )
                except Exception as exc:
                    ok, detail = False, str(exc)
                self._enqueue_event(
                    (
                        "file_mgr_result",
                        (dlg_id, "remove", (session_name, remote_target, ok, detail)),
                    )
                )

            self._run_io_task(
                _task, name="colab-file-rm", task_key=f"file_mgr_rm_{dlg_id}"
            )

        ttk.Button(
            nav_row, text="上级", style="Small.TButton", command=_go_parent, width=7
        ).grid(row=0, column=2, padx=(0, 4))
        ttk.Button(
            nav_row, text="刷新", style="Small.TButton", command=_refresh_dir, width=7
        ).grid(row=0, column=3)
        path_entry.bind("<Return>", lambda _e: _refresh_dir())
        tree.bind("<Double-1>", _on_tree_double_click)

        ttk.Button(
            btn_row,
            text="上传文件...",
            style="Accent.TButton",
            command=_upload_file,
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            btn_row,
            text="下载选中...",
            style="Small.TButton",
            command=_download_selected,
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            btn_row,
            text="删除选中",
            style="Danger.TButton",
            command=_remove_selected,
        ).pack(side="left")
        ttk.Button(
            btn_row, text="关闭", style="Small.TButton", command=win.destroy
        ).pack(side="right")

        _refresh_dir()
        return win

    def _handle_file_mgr_event(
        self, dlg_id: int, op_kind: str, payload: Any
    ) -> None:
        dlg_state = self._file_dialogs.get(dlg_id)
        if op_kind == "list":
            sess_name, requested_dir, ok, entries, detail = payload
            if not ok:
                detail_msg = ssh_helper.append_remediation(detail, detail)
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] 读取远程目录失败 ({sess_name}:{requested_dir})：{detail_msg}",
                )
                if dlg_state is not None:
                    win = dlg_state["win"]
                    try:
                        if win.winfo_exists():
                            dlg_state["status_var"].set(f"读取失败：{detail}")
                    except tk.TclError:
                        pass
                return

            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 已列出远程目录 {sess_name}:{requested_dir}（共 {len(entries)} 项）。",
            )
            if dlg_state is not None:
                win = dlg_state["win"]
                tree = dlg_state["tree"]
                try:
                    if not win.winfo_exists():
                        return
                    for item_id in tree.get_children():
                        tree.delete(item_id)
                    dlg_state["entries"] = list(entries)
                    for idx, entry in enumerate(entries):
                        display_name = (
                            f"{entry.name.rstrip('/')}/" if entry.is_dir else entry.name
                        )
                        kind_label = "目录" if entry.is_dir else "文件"
                        tag = "even" if idx % 2 == 0 else "odd"
                        tree.insert(
                            "",
                            tk.END,
                            iid=str(idx),
                            values=(display_name, kind_label, entry.remote_path),
                            tags=(tag,),
                        )
                    dlg_state["status_var"].set(
                        f"当前目录: {requested_dir} · 共 {len(entries)} 项（双击目录可进入）"
                    )
                except tk.TclError:
                    pass
        elif op_kind == "upload":
            sess_name, local_path, remote_path, ok, detail = payload
            if ok:
                self.append_log(
                    "SUCCESS",
                    f"[{_format_bjt_clock(self._clock())} BJT] 上传成功 ({sess_name})：{local_path} -> {remote_path} | {detail}",
                )
                if dlg_state is not None:
                    win = dlg_state["win"]
                    try:
                        if win.winfo_exists():
                            dlg_state["status_var"].set(
                                f"上传成功：{Path(local_path).name}"
                            )
                            refresh_fn = dlg_state.get("refresh_fn")
                            if callable(refresh_fn):
                                refresh_fn()
                    except tk.TclError:
                        pass
            else:
                detail_msg = ssh_helper.append_remediation(detail, detail)
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] 上传失败 ({sess_name})：{detail_msg}",
                )
                if dlg_state is not None:
                    win = dlg_state["win"]
                    try:
                        if win.winfo_exists():
                            dlg_state["status_var"].set(f"上传失败：{detail}")
                    except tk.TclError:
                        pass
        elif op_kind == "download":
            sess_name, remote_path, local_path, ok, detail = payload
            if ok:
                self.append_log(
                    "SUCCESS",
                    f"[{_format_bjt_clock(self._clock())} BJT] 下载成功 ({sess_name})：{remote_path} -> {local_path} | {detail}",
                )
                if dlg_state is not None:
                    win = dlg_state["win"]
                    try:
                        if win.winfo_exists():
                            dlg_state["status_var"].set(
                                f"已保存：{Path(local_path).name}"
                            )
                    except tk.TclError:
                        pass
            else:
                detail_msg = ssh_helper.append_remediation(detail, detail)
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] 下载失败 ({sess_name})：{detail_msg}",
                )
                if dlg_state is not None:
                    win = dlg_state["win"]
                    try:
                        if win.winfo_exists():
                            dlg_state["status_var"].set(f"下载失败：{detail}")
                    except tk.TclError:
                        pass
        elif op_kind == "remove":
            sess_name, remote_path, ok, detail = payload
            if ok:
                self.append_log(
                    "SUCCESS",
                    f"[{_format_bjt_clock(self._clock())} BJT] 已删除远程文件 ({sess_name})：{remote_path} | {detail}",
                )
                if dlg_state is not None:
                    win = dlg_state["win"]
                    try:
                        if win.winfo_exists():
                            dlg_state["status_var"].set(f"已删除：{remote_path}")
                            refresh_fn = dlg_state.get("refresh_fn")
                            if callable(refresh_fn):
                                refresh_fn()
                    except tk.TclError:
                        pass
            else:
                detail_msg = ssh_helper.append_remediation(detail, detail)
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] 删除失败 ({sess_name})：{detail_msg}",
                )
                if dlg_state is not None:
                    win = dlg_state["win"]
                    try:
                        if win.winfo_exists():
                            dlg_state["status_var"].set(f"删除失败：{detail}")
                    except tk.TclError:
                        pass

    def open_vscode_ssh_dialog(self) -> tk.Toplevel | None:
        """Open a non-modal VS Code Remote-SSH config & port-forwarding dialog."""
        if self._closing:
            return None
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在列表中选择一个活跃会话。",
            )
            return None
        if not session.name or session.name == "?":
            err_msg = ssh_helper.append_remediation(
                "孤儿会话 ([?]) 没有本地会话名称，无法生成 VS Code Remote-SSH 配置。",
                context="probe",
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return None

        raw_bin = self.colab_bin_var.get().strip() or "colab"
        colab_cmd = _APP_DIR / "colab.cmd"
        if raw_bin == "colab" and colab_cmd.is_file():
            effective_bin = str(colab_cmd)
        else:
            effective_bin = grabber.resolve_colab_bin(raw_bin) or raw_bin
        _, _, opts = self._build_runtime_global_opts()

        identity_path: str | None = None
        ssh_status = ssh_helper.check_ssh_prerequisites()
        if ssh_status.pubkey_path:
            priv_candidate = Path(ssh_status.pubkey_path).with_suffix("")
            if priv_candidate.is_file():
                identity_path = str(priv_candidate)

        palette = THEMES[self.current_theme]
        win = tk.Toplevel(self.root)
        self._register_dialog(win)
        win.title(f"VS Code Remote-SSH - {session.name}")
        win.configure(bg=palette["surface"])
        win.minsize(600, 420)
        win.geometry("680x480")

        self._next_file_dialog_id += 1
        theme_key = self._next_file_dialog_id

        ports_var = tk.StringVar(master=win, value="")
        remote_dir_var = tk.StringVar(master=win, value="/content")
        alias_var = tk.StringVar(master=win, value="")
        status_var = tk.StringVar(master=win, value="")

        frame = ttk.Frame(win, style="Surface.TFrame", padding=(12, 10))
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(3, weight=1)

        info_row = ttk.Frame(frame, style="Surface.TFrame")
        info_row.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        ttk.Label(
            info_row,
            text=f"会话: {session.name} ({session.hardware or '-'})",
            style="CardTitle.TLabel",
        ).pack(side="left")
        ttk.Label(
            info_row,
            textvariable=alias_var,
            style="Muted.TLabel",
        ).pack(side="right")

        ttk.Label(
            frame,
            text="端口转发（如 6006, 8888 或 7860:7860）:",
            style="Surface.TLabel",
        ).grid(row=1, column=0, sticky="w", pady=3, padx=(0, 8))
        ttk.Entry(frame, textvariable=ports_var).grid(
            row=1, column=1, sticky="ew", pady=3
        )

        ttk.Label(
            frame,
            text="远程工作目录:",
            style="Surface.TLabel",
        ).grid(row=2, column=0, sticky="w", pady=3, padx=(0, 8))
        ttk.Entry(frame, textvariable=remote_dir_var).grid(
            row=2, column=1, sticky="ew", pady=3
        )

        preview_wrap = ttk.Frame(frame, style="Surface.TFrame")
        preview_wrap.grid(row=3, column=0, columnspan=2, sticky="nsew", pady=(6, 6))
        preview_wrap.columnconfigure(0, weight=1)
        preview_wrap.rowconfigure(0, weight=1)

        preview_text = tk.Text(
            preview_wrap,
            width=72,
            height=11,
            wrap="none",
            undo=False,
            font=(MONO_FONT_FAMILY, 9),
            bg=palette["log_bg"],
            fg=palette["log_fg"],
            insertbackground=palette["log_fg"],
            selectbackground=palette["select_bg"],
            selectforeground=palette["select_fg"],
            relief="solid",
            bd=1,
            padx=8,
            pady=6,
            highlightthickness=0,
        )
        v_scroll = ttk.Scrollbar(
            preview_wrap, orient="vertical", command=preview_text.yview
        )
        h_scroll = ttk.Scrollbar(
            preview_wrap, orient="horizontal", command=preview_text.xview
        )
        preview_text.configure(
            yscrollcommand=v_scroll.set, xscrollcommand=h_scroll.set
        )
        preview_text.grid(row=0, column=0, sticky="nsew")
        v_scroll.grid(row=0, column=1, sticky="ns")
        h_scroll.grid(row=1, column=0, sticky="ew")

        ttk.Label(
            frame,
            textvariable=status_var,
            style="Muted.TLabel",
            wraplength=640,
            justify="left",
        ).grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 6))

        btn_row = ttk.Frame(frame, style="Surface.TFrame")
        btn_row.grid(row=5, column=0, columnspan=2, sticky="ew")

        def _build_entry() -> tuple[str, str] | None:
            try:
                spec = ports_var.get().strip()
                ports = ssh_helper.parse_forward_ports(spec) if spec else []
                return ssh_helper.build_vscode_ssh_config_entry(
                    effective_bin,
                    session.name,
                    forward_ports=ports,
                    global_opts=opts,
                    identity=identity_path,
                )
            except (ValueError, OSError) as exc:
                try:
                    if win.winfo_exists():
                        status_var.set(f"配置生成提示：{exc}")
                except tk.TclError:
                    pass
                return None

        def _refresh_preview(*_args: object) -> None:
            if self._closing:
                return
            entry = _build_entry()
            if entry is None:
                return
            alias, block = entry
            try:
                if not win.winfo_exists():
                    return
                alias_var.set(f"Host 别名: {alias}")
                preview_text.configure(state="normal")
                preview_text.delete("1.0", tk.END)
                preview_text.insert("1.0", block)
                preview_text.configure(state="disabled")
                if status_var.get().startswith("配置生成提示："):
                    status_var.set(
                        "就绪：可复制配置、写入 ~/.ssh/config 或直接用 VS Code 打开。"
                    )
            except tk.TclError:
                pass

        def _copy_config() -> None:
            entry = _build_entry()
            if entry is None:
                msg = status_var.get() or "端口转发格式无效，无法生成 SSH 配置。"
                self.append_log(
                    "WARN",
                    f"[{_format_bjt_clock(self._clock())} BJT] {msg}",
                )
                return
            alias, block = entry
            if self.copy_text_to_clipboard(block):
                msg = f"已复制 VS Code SSH 配置 ({alias}) 到剪贴板。"
                self.append_log(
                    "SUCCESS",
                    f"[{_format_bjt_clock(self._clock())} BJT] {msg}",
                )
                try:
                    if win.winfo_exists():
                        status_var.set(msg)
                except tk.TclError:
                    pass

        def _write_ssh_config() -> None:
            entry = _build_entry()
            if entry is None:
                msg = status_var.get() or "端口转发格式无效，无法写入 SSH 配置。"
                self.append_log(
                    "WARN",
                    f"[{_format_bjt_clock(self._clock())} BJT] {msg}",
                )
                return
            alias, block = entry
            try:
                ok, cfg_path, detail = ssh_helper.upsert_ssh_config_block(alias, block)
            except Exception as exc:
                ok, cfg_path, detail = False, Path("~/.ssh/config"), str(exc)
            if ok:
                msg = f"已写入 SSH 配置 ({alias}) 至 {cfg_path}：{detail}"
                self.append_log(
                    "SUCCESS",
                    f"[{_format_bjt_clock(self._clock())} BJT] {msg}",
                )
                try:
                    if win.winfo_exists():
                        status_var.set(msg)
                except tk.TclError:
                    pass
            else:
                err_msg = ssh_helper.append_remediation(detail, detail)
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] 写入 ~/.ssh/config 失败：{err_msg}",
                )
                try:
                    if win.winfo_exists():
                        status_var.set(f"写入失败：{detail}")
                except tk.TclError:
                    pass

        def _open_in_vscode() -> None:
            entry = _build_entry()
            if entry is None:
                msg = status_var.get() or "端口转发格式无效，无法打开 VS Code。"
                self.append_log(
                    "WARN",
                    f"[{_format_bjt_clock(self._clock())} BJT] {msg}",
                )
                return
            alias, block = entry
            try:
                ok, _cfg_path, detail = ssh_helper.upsert_ssh_config_block(alias, block)
            except Exception as exc:
                ok, detail = False, str(exc)
            if not ok:
                err_msg = ssh_helper.append_remediation(detail, detail)
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] 写入 ~/.ssh/config 失败：{err_msg}",
                )
                try:
                    if win.winfo_exists():
                        status_var.set(f"写入配置失败：{detail}")
                except tk.TclError:
                    pass
                return

            remote_dir = remote_dir_var.get().strip() or "/content"
            try:
                launch_ok, launch_msg = ssh_helper.launch_vscode_remote_ssh(
                    alias, remote_dir=remote_dir
                )
            except Exception as exc:
                launch_ok, launch_msg = False, str(exc)

            if launch_ok:
                msg = f"已拉起 VS Code Remote-SSH 连接 {alias} ({remote_dir})：{launch_msg}"
                self.append_log(
                    "SUCCESS",
                    f"[{_format_bjt_clock(self._clock())} BJT] {msg}",
                )
                try:
                    if win.winfo_exists():
                        status_var.set(msg)
                except tk.TclError:
                    pass
            else:
                err_msg = ssh_helper.append_remediation(launch_msg, launch_msg)
                self.append_log(
                    "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] 启动 VS Code 失败：{err_msg}",
                )
                try:
                    if win.winfo_exists():
                        status_var.set(f"启动 VS Code 失败：{launch_msg}")
                except tk.TclError:
                    pass

        ports_trace_id = ports_var.trace_add("write", _refresh_preview)

        def _update_theme(pal: dict[str, Any]) -> None:
            if not win.winfo_exists():
                return
            win.configure(bg=pal["surface"])
            preview_text.configure(
                bg=pal["log_bg"],
                fg=pal["log_fg"],
                insertbackground=pal["log_fg"],
                selectbackground=pal["select_bg"],
                selectforeground=pal["select_fg"],
            )

        self._dialog_theme_updaters[theme_key] = _update_theme

        def _on_destroy(event: tk.Event[Any]) -> None:
            if event.widget is win:
                self._dialog_theme_updaters.pop(theme_key, None)
                try:
                    ports_var.trace_remove("write", ports_trace_id)
                except tk.TclError:
                    pass

        win.bind("<Destroy>", _on_destroy, add="+")

        ttk.Button(
            btn_row,
            text="复制配置",
            style="Small.TButton",
            command=_copy_config,
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            btn_row,
            text="写入 ~/.ssh/config",
            style="Small.TButton",
            command=_write_ssh_config,
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            btn_row,
            text="用 VS Code 打开",
            style="Accent.TButton",
            command=_open_in_vscode,
        ).pack(side="left")
        ttk.Button(
            btn_row, text="关闭", style="Small.TButton", command=win.destroy
        ).pack(side="right")

        _refresh_preview()
        if not ssh_status.pubkey_path:
            status_var.set(
                "提示：尚未检测到 Ed25519/ECDSA 公钥，可先在主界面点击「SSH 密钥」生成；配置仍可预览或写入。"
            )
        else:
            status_var.set(
                "就绪：可复制配置、写入 ~/.ssh/config 或直接用 VS Code 打开。"
            )
        return win

    def export_selected_session_log_action(
        self, dest_path: Path | str | None = None
    ) -> bool:
        """Export CLI execution history of the selected session via `ops.export_session_log`."""
        session = self._get_selected_session()
        if session is None:
            self.append_log(
                "WARN",
                f"[{_format_bjt_clock(self._clock())} BJT] 请先在列表中选择一个活跃会话。",
            )
            return False
        if not session.name or session.name == "?":
            err_msg = ssh_helper.append_remediation(
                "孤儿会话 ([?]) 没有本地会话名称，无法导出执行历史。",
                context="probe",
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return False

        resolved_bin, env, opts = self._resolve_effective_bin()
        if resolved_bin is None:
            raw_bin = self.colab_bin_var.get().strip() or "colab"
            err_msg = ssh_helper.append_remediation(
                f"未找到可执行文件 '{raw_bin}'。"
            )
            self.append_log(
                "ERROR",
                f"[{_format_bjt_clock(self._clock())} BJT] {err_msg}",
            )
            return False

        target_path: Path | str | None = dest_path
        if target_path is None:
            safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", session.name).strip("._") or "session"
            chosen = filedialog.asksaveasfilename(
                parent=self.root,
                title=f"导出会话执行历史 ({session.name})",
                defaultextension=".ipynb",
                initialfile=f"{safe_name}_history.ipynb",
                filetypes=[
                    ("Jupyter Notebook", "*.ipynb"),
                    ("Markdown 文档", "*.md"),
                    ("纯文本日志", "*.txt"),
                    ("JSON Lines", "*.jsonl"),
                    ("所有文件", "*.*"),
                ],
            )
            if not chosen:
                return False
            target_path = chosen

        dest = Path(target_path)
        sess_name = session.name

        def _task() -> None:
            try:
                ok, detail = ops.export_session_log(
                    resolved_bin,
                    sess_name,
                    dest,
                    env,
                    opts,
                    runner=self._runner,
                    stop_event=self._op_stop_event,
                )
            except Exception as exc:
                ok, detail = False, str(exc)
            self._enqueue_event(
                ("export_session_log_result", (sess_name, str(dest), ok, detail))
            )

        return self._run_io_task(
            _task,
            name="colab-export-session-log",
            task_key="export_selected_session_log_action",
        )

    # ------------------------------------------------------------------
    # Notifications & alerts
    # ------------------------------------------------------------------

    def _preview_sound(self) -> None:
        if self._closing:
            return
        mode = self._label_to_key(
            self.sound_mode_label_var.get(), cfg_mod.SOUND_MODE_LABELS, "chime"
        )
        threading.Thread(
            target=lambda: grabber.play_alert_sound(mode=mode),
            name="colab-sound-preview",
            daemon=True,
        ).start()

    def preview_voice(self) -> None:
        """Speak a sample notification phrase using `grabber.send_voice_notification`."""
        if self._closing:
            return
        cfg = self.build_config_from_ui()
        sample = grabber.GrabSuccess(
            gpu=cfg.selected_accelerators[0] if cfg.selected_accelerators else "L4",
            session_name="preview-session",
            endpoint="preview-endpoint",
            url="https://colab.research.google.com/",
        )
        text = grabber.format_voice_text(
            cfg.voice_text_template, sample, clock=self._clock
        )
        fn = grabber.send_voice_notification
        is_mocked = getattr(fn, "__module__", "") != grabber.__name__
        if self._runner is not subprocess.run or is_mocked:
            fn(text)
            return

        def _speak() -> None:
            try:
                fn(text)
            except Exception as exc:
                self._enqueue_event(
                    (
                        "log",
                        (
                            "WARN",
                            f"[{_format_bjt_clock(self._clock())} BJT] 语音试听失败：{exc}",
                        ),
                    )
                )

        threading.Thread(
            target=_speak, name="colab-voice-preview", daemon=True
        ).start()

    _preview_voice = preview_voice

    def test_notifications(self) -> None:
        """Safely test enabled notification channels in a background thread."""
        cfg = self.build_config_from_ui()
        if cfg.enable_webhook:
            webhook_errors = [
                e
                for e in cfg_mod.validate_config(cfg)
                if "Webhook" in e or "Telegram" in e
            ]
            if webhook_errors:
                for err in webhook_errors:
                    self.append_log(
                        "ERROR",
                        f"[{_format_bjt_clock(self._clock())} BJT] Webhook 参数无效：{err}",
                    )
                return

        sample = grabber.GrabSuccess(
            gpu=cfg.selected_accelerators[0] if cfg.selected_accelerators else "L4",
            session_name="test-session",
            endpoint="test-endpoint-001",
            url="https://colab.research.google.com/",
        )
        self.append_log(
            "INFO",
            f"[{_format_bjt_clock(self._clock())} BJT] 正在测试已选通知方式（不会强行打开浏览器标签）...",
        )

        def _worker() -> None:
            try:
                grabber.notify_success(
                    sample,
                    open_browser=False,
                    desktop_notify=cfg.desktop_notify,
                    sound=cfg.sound,
                    sound_mode=cfg.sound_mode,
                    voice_notify=cfg.voice_notify,
                    voice_text_template=cfg.voice_text_template,
                    webhook_url=cfg.webhook_url if cfg.enable_webhook else None,
                    webhook_provider=cfg.webhook_provider,
                    telegram_chat_id=cfg.telegram_chat_id or None,
                    notify_cmd=cfg.notify_cmd if cfg.enable_notify_cmd else None,
                    notify_title_template=cfg.notify_title_template or None,
                    copy_url=False,
                    clipboard_fn=self._threadsafe_copy_to_clipboard,
                    clock=self._clock,
                    log_callback=lambda lvl, line: self._enqueue_event(
                        ("log", (lvl, line))
                    ),
                )
                if cfg.popup_alert:
                    self._enqueue_event(("grab_success", (sample, True, False)))
                self._enqueue_event(
                    (
                        "log",
                        (
                            "INFO",
                            f"[{_format_bjt_clock(self._clock())} BJT] 通知测试执行完成。",
                        ),
                    )
                )
            except Exception as exc:
                self._enqueue_event(
                    (
                        "log",
                        (
                            "ERROR",
                            f"[{_format_bjt_clock(self._clock())} BJT] 通知测试失败：{exc}",
                        ),
                    )
                )

        threading.Thread(
            target=_worker, name="colab-test-notify", daemon=True
        ).start()

    def _register_dialog(self, win: tk.Toplevel) -> None:
        self._open_dialogs.append(win)

        def _on_destroy(event: tk.Event[Any]) -> None:
            if event.widget is win:
                try:
                    self._open_dialogs.remove(win)
                except ValueError:
                    pass

        win.bind("<Destroy>", _on_destroy, add="+")

    def _show_readonly_text_dialog(
        self, title: str, content: str, *, width: int = 86, height: int = 22
    ) -> tk.Toplevel | None:
        if self._closing or not self.show_popups:
            return None

        palette = THEMES[self.current_theme]
        win = tk.Toplevel(self.root)
        self._register_dialog(win)
        win.title(title)
        win.configure(bg=palette["surface"])
        win.minsize(560, 320)

        frame = ttk.Frame(win, style="Surface.TFrame", padding=(12, 10))
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)

        text_box = tk.Text(
            frame,
            width=width,
            height=height,
            wrap="none",
            undo=False,
            font=(MONO_FONT_FAMILY, 9),
            bg=palette["log_bg"],
            fg=palette["log_fg"],
            insertbackground=palette["log_fg"],
            selectbackground=palette["select_bg"],
            selectforeground=palette["select_fg"],
            relief="solid",
            bd=1,
            padx=8,
            pady=6,
            highlightthickness=0,
        )
        v_scroll = ttk.Scrollbar(frame, orient="vertical", command=text_box.yview)
        h_scroll = ttk.Scrollbar(frame, orient="horizontal", command=text_box.xview)
        text_box.configure(yscrollcommand=v_scroll.set, xscrollcommand=h_scroll.set)

        text_box.insert("1.0", content)
        text_box.configure(state="disabled")

        text_box.grid(row=0, column=0, sticky="nsew")
        v_scroll.grid(row=0, column=1, sticky="ns")
        h_scroll.grid(row=1, column=0, sticky="ew")

        btns = ttk.Frame(frame, style="Surface.TFrame")
        btns.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Button(
            btns,
            text="复制内容",
            style="Small.TButton",
            command=lambda: self.copy_text_to_clipboard(content),
        ).pack(side="left")
        ttk.Button(
            btns, text="关闭", style="Small.TButton", command=win.destroy
        ).pack(side="right")
        return win

    def _handle_grab_success_side_effects(
        self,
        result: grabber.GrabSuccess,
        *,
        should_popup: bool,
        is_real_grab: bool,
    ) -> None:
        if should_popup:
            self._show_success_popup(result)
        if not is_real_grab or self._closing:
            return
        sess_name = (
            result.session_name.strip()
            if isinstance(result.session_name, str)
            else ""
        )
        if not sess_name or sess_name == "?":
            return
        self._record_session_observation(sess_name, result.gpu)
        already_listed = any(
            s.name == sess_name
            or (bool(result.endpoint) and s.endpoint == result.endpoint)
            for s in self._sessions
        )
        if not already_listed:
            self._update_sessions_table(
                [
                    *self._sessions,
                    grabber.SessionInfo(
                        name=sess_name,
                        endpoint=result.endpoint or "",
                        hardware=result.gpu,
                        raw_line=f"[{sess_name}] {result.endpoint or ''} | Hardware: {result.gpu}",
                        shape="High-RAM" if self.high_mem_var.get() else "Standard",
                    ),
                ]
            )
        else:
            self._refresh_monitor_status_label()
        use_stagger = self._runner is subprocess.run
        keep_alive_enabled = bool(self.enable_keep_alive_var.get())
        idle_guard_enabled = bool(self.enable_idle_guard_var.get())
        if keep_alive_enabled:
            self.start_keep_alive(
                sess_name,
                initial_delay_sec=3.0 if use_stagger else 0.0,
            )
        if idle_guard_enabled:
            ig_delay = (12.0 if keep_alive_enabled else 5.0) if use_stagger else 0.0
            self.start_idle_guard(
                sess_name,
                endpoint=result.endpoint,
                hardware=result.gpu,
                initial_delay_sec=ig_delay,
            )

        # 抢卡成功后，如勾选「独立调试展示窗口」且处于内核执行模式，自动弹出独立调试窗实时承接输出
        cur_mode = self._label_to_key(
            self.auto_run_mode_label_var.get(), cfg_mod.AUTO_RUN_MODE_LABELS, "kernel"
        )
        if (
            bool(self.auto_run_debug_window_var.get())
            and self.show_popups
            and cur_mode in ("kernel", "both")
        ):
            auto_run_on = bool(self.auto_run_notebook_var.get())
            if auto_run_on:
                self._active_autorun_session = sess_name
            self.open_kernel_debug_window(
                sess_name,
                session_url=result.url,
                auto_running=auto_run_on,
                start_immediately=False,
            )

    def _show_success_popup(self, result: grabber.GrabSuccess) -> None:
        if self._closing:
            return
        if not self.show_popups:
            self.append_log(
                "INFO",
                f"[{_format_bjt_clock(self._clock())} BJT] 置顶成功弹窗（无弹窗模式已写入日志）：{result.gpu} | {result.session_name} | {result.url or ''}",
            )
            return

        palette = THEMES[self.current_theme]
        win = tk.Toplevel(self.root)
        self._register_dialog(win)
        win.title("Colab 抢卡成功")
        win.resizable(False, False)
        win.configure(bg=palette["surface"])
        try:
            win.attributes("-topmost", True)
        except tk.TclError:
            pass

        frame = ttk.Frame(win, style="Surface.TFrame", padding=(18, 14))
        frame.pack(fill="both", expand=True)

        ttk.Label(
            frame,
            text=f"🎉 成功抢到 {result.gpu}！",
            style="CardTitle.TLabel",
        ).pack(anchor="w", pady=(0, 8))

        details = [
            f"会话名: {result.session_name}",
            f"Endpoint: {result.endpoint or '待查询'}",
            f"直连链接: {result.url or '无'}",
        ]
        if result.bound_notebook:
            details.append(
                f"绑定状态: {result.binding_note or '已绑定目标笔记本（打开即自动接入）'}"
            )
        ttk.Label(
            frame,
            text="\n".join(details),
            style="Surface.TLabel",
            wraplength=420,
            justify="left",
        ).pack(anchor="w", pady=(0, 12))

        btns = ttk.Frame(frame, style="Surface.TFrame")
        btns.pack(fill="x")
        if result.session_name and result.session_name != "?":
            sess_val = result.session_name
            url_hint = result.url
            ttk.Button(
                btns,
                text="📋 笔记状态与控制台",
                style="Accent.TButton",
                command=lambda: self.open_kernel_debug_window(
                    sess_val, session_url=url_hint, auto_running=False
                ),
            ).pack(side="left", padx=(0, 6))
        if result.url:
            url_val = result.url
            ttk.Button(
                btns,
                text="🌐 打开笔记手动运行",
                style="Small.TButton",
                command=lambda: grabber.open_session_in_browser(
                    url_val,
                    opener=self._browser_opener,
                    clock=self._clock,
                    log_callback=self.append_log,
                ),
            ).pack(side="left", padx=(0, 6))
            ttk.Button(
                btns,
                text="复制直连链接",
                style="Small.TButton",
                command=lambda: self.copy_text_to_clipboard(url_val),
            ).pack(side="left", padx=(0, 6))

        ttk.Button(
            btns, text="知道了", style="Small.TButton", command=win.destroy
        ).pack(side="right")

    # ------------------------------------------------------------------
    # Clipboard, event queue, timers, shutdown
    # ------------------------------------------------------------------

    def copy_text_to_clipboard(self, text: str) -> bool:
        """Copy `text` to OS clipboard safely from the main thread."""
        if not text or self._closing:
            return False
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
            return True
        except tk.TclError:
            return grabber.copy_to_clipboard(text)

    def _threadsafe_copy_to_clipboard(self, text: str) -> bool:
        if not text or self._closing:
            return False
        if threading.current_thread() is threading.main_thread():
            return self.copy_text_to_clipboard(text)
        done_event = threading.Event()
        result_box = [False]
        self._enqueue_event(("clipboard_copy", (text, done_event, result_box)))
        if done_event.wait(timeout=1.5):
            return result_box[0]
        if self._closing:
            return False
        return grabber.copy_to_clipboard(text)

    def _drain_clipboard_waiters(self) -> None:
        while not self._event_queue.empty():
            try:
                kind, payload = self._event_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "clipboard_copy":
                _text, done_event, _box = payload
                done_event.set()

    def _enqueue_event(self, event: tuple[str, Any]) -> None:
        """Enqueue a worker event into the bounded FIFO queue."""
        if self._closing:
            if event[0] == "clipboard_copy":
                _text, done_event, _box = event[1]
                done_event.set()
            return
        self._event_queue.put(event)
        if self._closing and event[0] == "clipboard_copy":
            self._drain_clipboard_waiters()

    def process_pending_events(self, max_events: int | None = None) -> None:
        """Drain queued worker events and update Tk/ttk widgets on main thread."""
        if self._closing:
            self._drain_clipboard_waiters()
            return

        processed = 0
        while (max_events is None or processed < max_events) and not self._event_queue.empty():
            try:
                kind, payload = self._event_queue.get_nowait()
            except queue.Empty:
                break
            processed += 1

            if kind == "log":
                level, line = payload
                self.append_log(level, line)
            elif kind == "status":
                self._handle_status_event(payload)
            elif kind == "sessions_result":
                ok, sessions, err = payload
                if ok:
                    self._update_sessions_table(sessions)
                    self.append_log(
                        "INFO",
                        f"[{_format_bjt_clock(self._clock())} BJT] 已刷新活跃会话，共 {len(sessions)} 个。",
                    )
                else:
                    err_msg = ssh_helper.append_remediation(err, err)
                    self.append_log(
                        "ERROR",
                        f"[{_format_bjt_clock(self._clock())} BJT] 刷新会话失败：{err_msg}",
                    )
            elif kind == "usage_result":
                ok, text = payload
                if ok:
                    strip_fn = getattr(grabber, "strip_colab_update_banner", None)
                    raw_text = str(text or "")
                    clean_text = strip_fn(raw_text) if callable(strip_fn) else raw_text
                    lines = [ln.strip() for ln in clean_text.splitlines() if ln.strip()]
                    summary = " | ".join(lines[:3]) if lines else "无配额详情"
                    self.usage_var.set(f"账户配额: {summary}")
                    self.append_log(
                        "INFO",
                        f"[{_format_bjt_clock(self._clock())} BJT] 账户配额信息：\n{clean_text}",
                    )
                else:
                    err_msg = ssh_helper.append_remediation(text, text)
                    if "解决办法：" not in err_msg and "解决办法:" not in err_msg:
                        err_msg = (
                            f"{err_msg} | 解决办法：请点击工具栏「OAuth 登录」重新授权，"
                            "并核对网络连接或代理设置后重试。"
                        )
                    self.usage_var.set(f"账户配额查询失败: {text}")
                    self.append_log(
                        "ERROR",
                        f"[{_format_bjt_clock(self._clock())} BJT] 查询配额失败：{err_msg}",
                    )
            elif kind == "stop_session_result":
                if isinstance(payload, tuple) and len(payload) == 4:
                    target, ok, detail, raw_sess_name = payload
                else:
                    target, ok, detail = payload
                    raw_sess_name = target
                if ok:
                    self.append_log(
                        "SUCCESS",
                        f"[{_format_bjt_clock(self._clock())} BJT] 已释放会话 {target}：{detail}",
                    )
                    if raw_sess_name and raw_sess_name != "?":
                        self._session_started_at.pop(raw_sess_name, None)
                        self._session_hardware.pop(raw_sess_name, None)
                        if self._keep_alive_session == raw_sess_name:
                            self.stop_keep_alive(silent=True)
                        if self._idle_guard_session == raw_sess_name:
                            self.stop_idle_guard(silent=True)
                    self.refresh_sessions()
                else:
                    detail_msg = ssh_helper.append_remediation(detail, detail)
                    self.append_log(
                        "ERROR",
                        f"[{_format_bjt_clock(self._clock())} BJT] 释放会话 {target} 失败：{detail_msg}",
                    )
            elif kind == "doctor_result":
                report = payload
                formatted = ops.format_doctor_report(report)
                level = "INFO" if report.ok else "WARN"
                self.append_log(
                    level,
                    f"[{_format_bjt_clock(self._clock())} BJT] 环境自检结果：\n{formatted}",
                )
                if self.show_popups:
                    self._show_readonly_text_dialog("环境自检报告 (Doctor)", formatted)
            elif kind == "probe_result":
                res = payload
                channel = getattr(res, "probe_channel", "ssh") or "ssh"
                if res.status_ok and res.ssh_ok is not False:
                    level = "SUCCESS"
                    if channel == "proxy" and "代理" not in res.detail:
                        ch_tag = " [代理通道]"
                    elif channel == "exec" and "内核探针" not in res.detail:
                        ch_tag = " [内核通道]"
                    else:
                        ch_tag = ""
                    detail_msg = res.detail
                elif res.status_ok:
                    level = "WARN"
                    ch_tag = ""
                    detail_msg = ssh_helper.append_remediation(
                        res.detail, res.detail, context="probe"
                    )
                else:
                    level = "ERROR"
                    ch_tag = ""
                    detail_msg = ssh_helper.append_remediation(
                        res.detail, res.detail, context="probe"
                    )
                self.append_log(
                    level,
                    f"[{_format_bjt_clock(self._clock())} BJT] 会话健康探针 ({res.session_name}){ch_tag}：{detail_msg}",
                )
            elif kind == "telemetry_result":
                sess_name, ok, sample, detail = payload
                if ok:
                    self._last_telemetry_text = (
                        _format_telemetry_brief(sample)
                        if sample is not None
                        else detail
                    )
                    self._refresh_monitor_status_label()
                    self.append_log(
                        "INFO",
                        f"[{_format_bjt_clock(self._clock())} BJT] GPU 遥测 ({sess_name})：{detail}",
                    )
                else:
                    detail_msg = ssh_helper.append_remediation(
                        detail, detail, context="telemetry"
                    )
                    self.append_log(
                        "WARN",
                        f"[{_format_bjt_clock(self._clock())} BJT] GPU 遥测失败 ({sess_name})：{detail_msg}",
                    )
            elif kind == "restart_kernel_result":
                sess_name, ok, detail = payload
                detail_msg = (
                    detail
                    if ok
                    else ssh_helper.append_remediation(
                        detail, detail, context="restart_kernel"
                    )
                )
                self.append_log(
                    "SUCCESS" if ok else "ERROR",
                    f"[{_format_bjt_clock(self._clock())} BJT] {detail_msg}",
                )
            elif kind == "create_cpu_result":
                ok, sess_name, detail = payload
                if ok:
                    self.append_log(
                        "SUCCESS",
                        f"[{_format_bjt_clock(self._clock())} BJT] 已创建 CPU 会话 {sess_name or ''}：{detail}",
                    )
                    self.refresh_sessions()
                else:
                    detail_msg = ssh_helper.append_remediation(
                        detail, detail, context="create_cpu"
                    )
                    self.append_log(
                        "ERROR",
                        f"[{_format_bjt_clock(self._clock())} BJT] 创建 CPU 会话失败：{detail_msg}",
                    )
            elif kind == "keep_alive_status":
                state = str(payload.get("state", ""))
                if state == "keep_alive":
                    res = payload.get("result")
                    if res is not None:
                        if res.status_ok and res.ssh_ok is not False:
                            channel = getattr(res, "probe_channel", "ssh") or "ssh"
                            if channel == "proxy":
                                ch_suffix = ", 代理心跳"
                            elif channel == "exec":
                                ch_suffix = ", 内核通道"
                            else:
                                ch_suffix = ""
                            self._keep_alive_status_text = (
                                f"保活正常 ({res.session_name}{ch_suffix}, {res.latency_ms}ms)"
                            )
                        else:
                            self._keep_alive_status_text = (
                                f"保活异常 ({res.session_name}: {res.kernel_status})"
                            )
                        self._refresh_monitor_status_label()
                elif state == "keep_alive_stopped":
                    self._keep_alive_status_text = "保活已停止"
                    self._refresh_monitor_status_label()
                    res = payload.get("result")
                    kernel_status = (
                        getattr(res, "kernel_status", "") if res is not None else ""
                    )
                    if kernel_status == "NOT_FOUND" and not self._closing:
                        sess_name = (
                            getattr(res, "session_name", "")
                            or self._keep_alive_session
                            or ""
                        )
                        if sess_name:
                            self._session_started_at.pop(sess_name, None)
                            self._session_hardware.pop(sess_name, None)
                            if self._idle_guard_session == sess_name:
                                self.stop_idle_guard(silent=True)
                        self.refresh_sessions()
                        if (
                            bool(self.auto_regrab_on_disconnect_var.get())
                            and not self._is_grabbing
                        ):
                            self.append_log(
                                "WARN",
                                f"[{_format_bjt_clock(self._clock())} BJT] 保活确认会话 {sess_name or '-'} 已释放 (NOT_FOUND)，"
                                "将自动重新拉起抢卡循环...",
                            )
                            if self._auto_regrab_after_id is None:
                                self._auto_regrab_after_id = self._schedule_after(
                                    500, self._trigger_auto_regrab
                                )
            elif kind == "keep_alive_alert":
                _sess_name, _msg = payload
                self._refresh_monitor_status_label()
            elif kind == "keep_alive_finished":
                _target, stop_evt = payload
                if self._keep_alive_stop_event is stop_evt:
                    self._keep_alive_stop_event = None
                    self._keep_alive_thread = None
                    self._keep_alive_session = None
                    self._keep_alive_status_text = "保活未开启"
                    try:
                        self.keep_alive_btn.configure(text="保活心跳")
                    except tk.TclError:
                        pass
                    self._refresh_monitor_status_label()
            elif kind == "idle_guard_status":
                state = str(payload.get("state", ""))
                sess_name = str(payload.get("session_name", ""))
                if state == "idle_guard":
                    sample = payload.get("sample")
                    decision = payload.get("decision")
                    if sample is not None:
                        self._last_telemetry_text = _format_telemetry_brief(sample)
                    if decision is not None:
                        if payload.get("kernel_busy"):
                            self._idle_guard_status_text = (
                                f"防空烧活跃 ({sess_name}, 笔记运行中)"
                            )
                        elif decision.action == "idle_counting":
                            self._idle_guard_status_text = (
                                f"防空烧空载 {decision.idle_minutes:.1f}m ({sess_name})"
                            )
                        elif decision.action == "alert":
                            self._idle_guard_status_text = f"防空烧预警 ({sess_name})"
                        elif decision.action == "stop":
                            self._idle_guard_status_text = f"防空烧关机 ({sess_name})"
                        else:
                            self._idle_guard_status_text = f"防空烧活跃 ({sess_name})"
                    self._refresh_monitor_status_label()
                elif state == "idle_stopped":
                    self._idle_guard_status_text = "防空烧已关机"
                    self._refresh_monitor_status_label()
                    if payload.get("stop_ok"):
                        self.refresh_sessions()
                elif state == "idle_guard_skipped":
                    self._idle_guard_status_text = "防空烧跳过(非GPU)"
                    self._refresh_monitor_status_label()
                elif state == "idle_guard_stopped":
                    reason = str(payload.get("reason", ""))
                    self._idle_guard_status_text = (
                        "防空烧已停止(认证失效)"
                        if reason == "AUTH_ERROR"
                        else "防空烧已停止(会话失效)"
                    )
                    if reason == "NOT_FOUND" and sess_name:
                        self._session_started_at.pop(sess_name, None)
                        self._session_hardware.pop(sess_name, None)
                        self.refresh_sessions()
                    self._refresh_monitor_status_label()
            elif kind == "idle_guard_alert":
                _target, _decision, _sample = payload
                self._refresh_monitor_status_label()
            elif kind == "idle_guard_finished":
                _target, stop_evt = payload
                if self._idle_guard_stop_event is stop_evt:
                    self._idle_guard_stop_event = None
                    self._idle_guard_thread = None
                    self._idle_guard_session = None
                    if self._idle_guard_status_text not in (
                        "防空烧已关机",
                        "防空烧跳过(非GPU)",
                    ):
                        self._idle_guard_status_text = "防空烧未开启"
                    try:
                        self.idle_guard_btn.configure(text="防空烧")
                    except tk.TclError:
                        pass
                    self._refresh_monitor_status_label()
            elif kind == "open_url_ready":
                session_name, url, err = payload
                if err or not url:
                    self.append_log(
                        "ERROR",
                        f"[{_format_bjt_clock(self._clock())} BJT] 打开会话 {session_name} 失败：{err or '无法生成链接'}",
                    )
                else:
                    grabber.open_session_in_browser(
                        url,
                        opener=self._browser_opener,
                        clock=self._clock,
                        log_callback=self.append_log,
                    )
            elif kind == "copy_url_ready":
                session_name, url, err = payload
                if err or not url:
                    self.append_log(
                        "ERROR",
                        f"[{_format_bjt_clock(self._clock())} BJT] 复制会话 {session_name} 链接失败：{err or '无法生成链接'}",
                    )
                elif self.copy_text_to_clipboard(url):
                    self.append_log(
                        "INFO",
                        f"[{_format_bjt_clock(self._clock())} BJT] 已复制会话 {session_name} 的直连链接：{url}",
                    )
            elif kind == "run_notebook_browser_result":
                if isinstance(payload, tuple) and len(payload) >= 4:
                    sess_name, autorun_url, err, reason = payload[:4]
                else:
                    sess_name, autorun_url, err = payload
                    reason = ""
                if err or not autorun_url:
                    detail_msg = ssh_helper.append_remediation(
                        err or "无法生成链接", err or "", context="run_notebook"
                    )
                    self.append_log(
                        "ERROR",
                        f"[{_format_bjt_clock(self._clock())} BJT] 生成自动运行链接失败 ({sess_name})：{detail_msg}",
                    )
                elif reason == "drive_kernel_fallback":
                    self.copy_text_to_clipboard(autorun_url)
                    self.append_log(
                        "INFO",
                        f"[{_format_bjt_clock(self._clock())} BJT] [AutoRun] 目标为 Google Drive 链接，"
                        f"受 drive.file 权限限制无法由内核直接下载；已附加 #colab_auto_run=1 并在浏览器打开会话 {sess_name} 交由油猴脚本运行"
                        "（请确认浏览器已安装 colab_autorun.user.js；如需无浏览器内核执行，请填写本地 .ipynb 或 /content/drive/... 路径）。",
                    )
                    grabber.open_session_in_browser(
                        autorun_url,
                        opener=self._browser_opener,
                        clock=self._clock,
                        log_callback=self.append_log,
                    )
                else:
                    copied = self.copy_text_to_clipboard(autorun_url)
                    if copied:
                        self.append_log(
                            "SUCCESS",
                            f"[{_format_bjt_clock(self._clock())} BJT] [油猴自动运行] 已生成并复制会话 {sess_name} 的 #colab_auto_run=1 链接：{autorun_url}（请在已安装油猴脚本的浏览器中打开以触发全部运行；也可点击「复制油猴脚本」或切换「内核直接执行」一键运行）。",
                        )
                    else:
                        self.append_log(
                            "INFO",
                            f"[{_format_bjt_clock(self._clock())} BJT] [油猴自动运行] 已生成会话 {sess_name} 的 #colab_auto_run=1 链接：{autorun_url}（可搭配油猴脚本或切换「内核直接执行」一键运行）。",
                        )
            elif kind == "file_mgr_result":
                dlg_id, op_kind, fm_payload = payload
                self._handle_file_mgr_event(dlg_id, op_kind, fm_payload)
            elif kind == "export_session_log_result":
                sess_name, dest_str, ok, detail = payload
                if ok:
                    self.append_log(
                        "SUCCESS",
                        f"[{_format_bjt_clock(self._clock())} BJT] 已导出会话 {sess_name} 执行历史至 {dest_str}：{detail}",
                    )
                else:
                    detail_msg = ssh_helper.append_remediation(detail, detail)
                    self.append_log(
                        "WARN" if "暂无" in detail_msg else "ERROR",
                        f"[{_format_bjt_clock(self._clock())} BJT] 导出会话 {sess_name} 执行历史失败：{detail_msg}",
                    )
            elif kind == "nb_probe_result":
                sess_name, snap, quiet = payload
                merged = dict(self._session_nb_states.get(sess_name) or {})
                for k in ("status", "status_text", "public_url", "preset_id", "drafting", "model_id", "service", "gpu", "updated_at"):
                    if snap.get(k):
                        merged[k] = snap[k]
                self._session_nb_states[sess_name] = merged
                self._refresh_notebook_status_strip()

                if sess_name in self._debug_windows:
                    st_code = str(snap.get("status") or "idle")
                    st_text = str(snap.get("status_text") or "⚪ 空闲")
                    bg_map = {"ready": "#059669", "running": "#d97706", "error": "#dc2626", "stopped": "#64748b", "idle": "#475569"}
                    self._set_debug_window_status(sess_name, st_text, bg_map.get(st_code, "#475569"))
                    if snap.get("public_url"):
                        url_v = self._debug_windows[sess_name].get("public_url_var")
                        if url_v is not None:
                            url_v.set(str(snap["public_url"]))
                    if not quiet:
                        summary_parts = [f"内核={snap.get('kernel_state', 'UNKNOWN')}", f"状态={st_text}"]
                        if snap.get("preset_id"):
                            summary_parts.append(f"模板={snap['preset_id']}")
                        if snap.get("drafting"):
                            summary_parts.append(f"投机={snap['drafting']}")
                        if snap.get("gpu"):
                            summary_parts.append(str(snap["gpu"]))
                        self._append_debug_window_line(
                            sess_name,
                            "SUCCESS" if st_code == "ready" else ("WARN" if st_code == "running" else "INFO"),
                            f"[{_format_bjt_clock(self._clock())} BJT] [远端探活] " + " | ".join(summary_parts),
                        )
                        if snap.get("public_url"):
                            self._append_debug_window_line(
                                sess_name, "URL", f"[远端探活] 🌍 外部公网 OpenAI Base URL: {snap['public_url']}"
                            )
                        cli_hist = snap.get("cli_history_lines") or []
                        if cli_hist:
                            self._append_debug_window_line(
                                sess_name,
                                "INFO",
                                f"─── 从 colab log 恢复历史输出 ({len(cli_hist)} 行) ───",
                                replay=True,
                            )
                            for hl in cli_hist[-25:]:
                                self._append_debug_window_line(
                                    sess_name, "INFO", hl, replay=True
                                )
                        rem_logs = snap.get("remote_logs") or []
                        if rem_logs:
                            self._append_debug_window_line(
                                sess_name,
                                "INFO",
                                f"─── 远端服务最新日志 ({len(rem_logs)} 行) ───",
                                replay=True,
                            )
                            for rl in rem_logs[-15:]:
                                self._append_debug_window_line(
                                    sess_name, "INFO", rl, replay=True
                                )
            elif kind == "debug_win_url":
                sess_name, resolved_u = payload
                entry = self._debug_windows.get(sess_name)
                if entry is not None and resolved_u:
                    entry["session_url"] = resolved_u
            elif kind == "debug_win_log":
                sess_name, lvl, line = payload
                self._record_nb_log_line(sess_name, lvl, line)
                self._append_debug_window_line(sess_name, lvl, line)
                # 同步保留关键状态到主日志，关闭反向镜像以避免重复写入
                if "[AutoRun]" in line or lvl in ("WARN", "ERROR", "SUCCESS"):
                    self.append_log(lvl, line, _mirror_debug=False)
            elif kind == "debug_win_interrupt_done":
                sess_name, ok_int, _msg_int = payload
                entry = self._debug_windows.get(sess_name)
                if entry is not None and not entry.get("running"):
                    if ok_int:
                        self._set_debug_window_status(
                            sess_name, "🟢 已发中断，核对中...", "#059669"
                        )
                        if self._runner is subprocess.run and not self._closing:
                            def _probe_after_interrupt(sn: str = sess_name) -> None:
                                cur = self._debug_windows.get(sn)
                                if (
                                    not self._closing
                                    and cur is not None
                                    and not cur.get("running")
                                ):
                                    self._trigger_remote_notebook_probe(sn, quiet=False)

                            self._schedule_after(400, _probe_after_interrupt)
                    else:
                        self._set_debug_window_status(
                            sess_name, "⚠️ 中断未成功", "#d97706"
                        )
            elif kind == "debug_win_done":
                sess_name, res = payload
                entry = self._debug_windows.get(sess_name)
                if entry is not None:
                    on_done = entry.get("on_run_done")
                    if callable(on_done):
                        on_done(res)
                    else:
                        entry["running"] = False
                        entry["post_grab_auto"] = False
                if self._active_autorun_session == sess_name:
                    self._active_autorun_session = None
                self._flush_dirty_nb_states()
                if res.ok:
                    cur_pub = (self._session_nb_states.get(sess_name) or {}).get("public_url") or ""
                    st_lbl = "🟢 服务在线" if cur_pub else "✅ 执行完成"
                    saved_now = nb_runner.save_session_nb_state(
                        sess_name,
                        {"status": "ready", "status_text": st_lbl},
                        store_path=self._nb_state_store_path,
                    )
                    if saved_now:
                        self._session_nb_states[sess_name] = saved_now
                        self._refresh_notebook_status_strip()
                    self._set_debug_window_status(sess_name, st_lbl, "#059669")
                    self._append_debug_window_line(
                        sess_name,
                        "SUCCESS",
                        f"[{_format_bjt_clock(self._clock())} BJT] ✅ 内核直接执行完成：{res.detail}",
                    )
                    self.append_log(
                        "SUCCESS",
                        f"[{_format_bjt_clock(self._clock())} BJT] 内核调试执行完成 ({sess_name})：{res.detail}",
                    )
                else:
                    stop_evt_set = bool(
                        entry is not None
                        and entry.get("stop_evt") is not None
                        and entry["stop_evt"].is_set()
                    )
                    detail_txt = str(getattr(res, "detail", "") or "")
                    stopped = (
                        "已收到停止信号" in detail_txt
                        or "已手动停止" in detail_txt
                        or stop_evt_set
                    )
                    is_kernel_busy = (not stopped) and (
                        getattr(res, "source", "") == "kernel_busy"
                    )
                    if stopped:
                        st_code, st_lbl, st_bg = "stopped", "⏹ 已手动停止", "#64748b"
                        log_lvl, log_icon = "WARN", "⏹"
                    elif is_kernel_busy:
                        st_code, st_lbl, st_bg = "running", "⚠️ 内核正忙", "#d97706"
                        log_lvl, log_icon = "WARN", "⚠️"
                        if "忙时自动中断" not in detail_txt:
                            hint_suffix = "（提示：可点击「⏹ 停止当前执行」发送中断，或勾选「忙时自动中断」/ 使用主界面「重启内核」后重试。）"
                            detail_txt = f"{detail_txt}{hint_suffix}" if detail_txt else hint_suffix.strip("（）")
                    else:
                        st_code, st_lbl, st_bg = "error", "❌ 执行失败", "#dc2626"
                        log_lvl, log_icon = "ERROR", "❌"
                    saved_now = nb_runner.save_session_nb_state(
                        sess_name,
                        {"status": st_code, "status_text": st_lbl},
                        store_path=self._nb_state_store_path,
                    )
                    if saved_now:
                        self._session_nb_states[sess_name] = saved_now
                        self._refresh_notebook_status_strip()
                    self._set_debug_window_status(sess_name, st_lbl, st_bg)
                    self._append_debug_window_line(
                        sess_name,
                        log_lvl,
                        f"[{_format_bjt_clock(self._clock())} BJT] {log_icon} {detail_txt}",
                    )
                    self.append_log(
                        log_lvl,
                        f"[{_format_bjt_clock(self._clock())} BJT] {'内核检测到远端正忙' if is_kernel_busy else '内核调试执行未完成'} ({sess_name})：{detail_txt}",
                    )
            elif kind == "debug_win_perf":
                sess_name, metrics = payload
                if not isinstance(metrics, Mapping):
                    continue
                entry = self._debug_windows.get(sess_name)
                if entry is not None:
                    apply_fn = entry.get("apply_perf_metrics")
                    if callable(apply_fn):
                        apply_fn(metrics)
                raw_pub = str(metrics.get("public_url") or "").strip()
                raw_oai = str(metrics.get("openai_url") or "").strip()
                effective_url = ""
                if raw_pub or raw_oai:
                    effective_url = raw_oai or (
                        raw_pub if raw_pub.endswith("/v1") else f"{raw_pub.rstrip('/')}/v1"
                    )
                    if entry is not None and effective_url:
                        url_v = entry.get("public_url_var")
                        if url_v is not None:
                            try:
                                url_v.set(effective_url)
                            except tk.TclError:
                                pass
                if (metrics.get("ok") and not metrics.get("busy_skipped")) or effective_url:
                    prev_st = self._session_nb_states.get(sess_name) or {}
                    patch: dict[str, Any] = {}
                    if effective_url:
                        patch["public_url"] = effective_url
                        patch["openai_url"] = effective_url
                    k_state_raw = str(metrics.get("kernel_state") or "").strip().upper()
                    eng_state = str(metrics.get("engine_state") or "").strip().lower()
                    if metrics.get("service_online"):
                        patch["status"] = "ready"
                        patch["status_text"] = (
                            "⚡ 正在推理" if eng_state == "inferring" else "🟢 服务在线"
                        )
                    elif prev_st.get("status"):
                        prev_status = str(prev_st.get("status") or "")
                        prev_status_txt = str(prev_st.get("status_text") or "")
                        if k_state_raw == "BUSY":
                            patch["status"] = "running"
                            patch["status_text"] = "⚡ 远端内核执行中 (BUSY)"
                        elif (
                            metrics.get("service")
                            or prev_st.get("service")
                            or prev_st.get("public_url")
                            or prev_status_txt in ("🟢 服务在线", "⚡ 正在推理")
                            or prev_status_txt.endswith("在线就绪")
                        ):
                            patch["status"] = "idle"
                            patch["status_text"] = "🔴 引擎离线/未部署"
                        elif prev_status == "running" and not (entry and entry.get("running")):
                            patch["status"] = "idle"
                            patch["status_text"] = "🟢 内核空闲"
                    prof = metrics.get("profile")
                    if isinstance(prof, Mapping):
                        if prof.get("preset_id"):
                            patch["preset_id"] = str(prof["preset_id"])
                        if prof.get("drafting"):
                            patch["drafting"] = str(prof["drafting"])
                    if metrics.get("model_id"):
                        patch["model_id"] = str(metrics.get("model_id"))
                    if metrics.get("service"):
                        patch["service"] = str(metrics.get("service"))
                    gpu_info = metrics.get("gpu")
                    if isinstance(gpu_info, Mapping) and gpu_info.get("name"):
                        gpu_nm = str(gpu_info["name"])
                        mem_tot = _safe_float(gpu_info.get("mem_total_gb"), 0.0)
                        patch["gpu"] = f"{gpu_nm} ({mem_tot:.0f}GB)" if mem_tot > 0 else gpu_nm
                    if patch and any(prev_st.get(k) != v for k, v in patch.items()):
                        saved_now = nb_runner.save_session_nb_state(
                            sess_name,
                            patch,
                            store_path=self._nb_state_store_path,
                        )
                        if saved_now:
                            self._session_nb_states[sess_name] = saved_now
                            self._refresh_notebook_status_strip()
                k_state = str(metrics.get("kernel_state") or "").strip().upper()
                if k_state in ("NOT_FOUND", "AUTH_ERROR") and entry is not None:
                    stop_mon = entry.get("stop_monitor")
                    if callable(stop_mon):
                        stop_mon()
                    self._append_debug_window_line(
                        sess_name,
                        "WARN",
                        f"[性能监控] 远端会话状态为 {k_state}，已自动停止轮询。",
                    )
            elif kind == "run_notebook_result":
                sess_name, res, mode, autorun_url = payload
                if self._active_autorun_session == sess_name:
                    self._active_autorun_session = None
                self._flush_dirty_nb_states()
                if res.ok:
                    cur_pub = (self._session_nb_states.get(sess_name) or {}).get("public_url") or ""
                    st_lbl = "🟢 服务在线" if cur_pub else "✅ 执行完成"
                    saved_now = nb_runner.save_session_nb_state(
                        sess_name,
                        {"status": "ready", "status_text": st_lbl},
                        store_path=self._nb_state_store_path,
                    )
                    if saved_now:
                        self._session_nb_states[sess_name] = saved_now
                        self._refresh_notebook_status_strip()
                    cells_suffix = f" [{res.cells_hint}]" if getattr(res, "cells_hint", "") else ""
                    self.append_log(
                        "SUCCESS",
                        f"[{_format_bjt_clock(self._clock())} BJT] 自动运行笔记本成功 ({sess_name}, {res.source}){cells_suffix}：{res.detail}",
                    )
                    if mode == "both" and autorun_url:
                        if self.copy_text_to_clipboard(autorun_url):
                            self.append_log(
                                "INFO",
                                f"[{_format_bjt_clock(self._clock())} BJT] [双重模式] 已同步复制 #colab_auto_run=1 网页链接，可搭配油猴脚本使用：{autorun_url}",
                            )
                else:
                    stopped = (
                        "已收到停止信号" in (res.detail or "")
                        or "已手动停止" in (res.detail or "")
                    )
                    st_lbl = "⏹ 已手动停止" if stopped else "❌ 执行失败"
                    saved_now = nb_runner.save_session_nb_state(
                        sess_name,
                        {"status": "stopped" if stopped else "error", "status_text": st_lbl},
                        store_path=self._nb_state_store_path,
                    )
                    if saved_now:
                        self._session_nb_states[sess_name] = saved_now
                        self._refresh_notebook_status_strip()
                    detail_msg = ssh_helper.append_remediation(
                        res.detail, res.detail, context="run_notebook"
                    )
                    self.append_log(
                        "ERROR",
                        f"[{_format_bjt_clock(self._clock())} BJT] 自动运行笔记本失败 ({sess_name})：{detail_msg}",
                    )
            elif kind == "grab_success":
                if isinstance(payload, tuple) and len(payload) == 3:
                    result, should_popup, is_real_grab = payload
                else:
                    result, should_popup = payload
                    is_real_grab = False
                self._handle_grab_success_side_effects(
                    result,
                    should_popup=bool(should_popup),
                    is_real_grab=bool(is_real_grab),
                )
            elif kind == "grab_finished":
                self._is_grabbing = False
                self._grab_thread = None
                self._active_autorun_session = None
                for entry in self._debug_windows.values():
                    if entry.get("post_grab_auto"):
                        entry["running"] = False
                        entry["post_grab_auto"] = False
                        sync_fn = entry.get("sync_idle_controls")
                        if callable(sync_fn):
                            sync_fn()
                self._flush_dirty_nb_states()
                try:
                    self.start_stop_btn.configure(
                        text="▶ 开始抢卡", style="Accent.TButton"
                    )
                    self.dry_run_btn.configure(state="normal")
                except tk.TclError:
                    pass
                if self._current_state in (
                    "running",
                    "checking",
                    "requesting",
                    "waiting_window",
                    "sleeping",
                    "grabbed_partial",
                ):
                    self._apply_status_pill("stopped")
            elif kind == "clipboard_copy":
                text, done_event, result_box = payload
                try:
                    result_box[0] = self.copy_text_to_clipboard(text)
                finally:
                    done_event.set()

    def _handle_status_event(self, payload: dict[str, Any]) -> None:
        state = str(payload.get("state", ""))
        if state == "sessions_updated":
            sessions = payload.get("sessions")
            if isinstance(sessions, list):
                self._update_sessions_table(sessions)
            return

        if "round_num" in payload:
            self._round_num = int(payload["round_num"])
        if "grabbed_count" in payload:
            self._grabbed_count = int(payload["grabbed_count"])
        if "target_count" in payload:
            self._target_count = int(payload["target_count"])
        self._refresh_stats_label()

        guard_status = payload.get("guard_status")
        if isinstance(guard_status, Mapping):
            self.guard_status_var.set(_format_guard_status_text(guard_status))

        if state:
            self._apply_status_pill(state)

    def _schedule_after(
        self, delay_ms: int, callback: Callable[[], None]
    ) -> str | None:
        if self._closing:
            return None
        aid_holder: list[str | None] = [None]

        def _wrapped() -> None:
            if aid_holder[0] is not None:
                self._after_ids.discard(aid_holder[0])
            callback()

        try:
            aid = self.root.after(delay_ms, _wrapped)
            aid_holder[0] = aid
            self._after_ids.add(aid)
            return aid
        except tk.TclError:
            return None

    def _schedule_clock_tick(self) -> None:
        if self._closing:
            return
        try:
            aid = self.root.after(1000, self._on_clock_tick)
        except tk.TclError:
            return
        self._clock_after_id = aid
        self._after_ids.add(aid)

    def _on_clock_tick(self) -> None:
        if self._clock_after_id is not None:
            self._after_ids.discard(self._clock_after_id)
            self._clock_after_id = None
        if self._closing:
            return
        try:
            self.clock_var.set(f"北京时间 {_format_bjt_clock(self._clock())}")
        except tk.TclError:
            return
        if self._session_started_at:
            try:
                self._refresh_monitor_status_label()
            except tk.TclError:
                pass
        self._schedule_clock_tick()

    def _next_event_poll_delay_ms(self) -> int:
        if not self._event_queue.empty():
            return 100
        if (
            self._is_grabbing
            or self._keep_alive_stop_event is not None
            or self._idle_guard_stop_event is not None
        ):
            return 100
        with self._inflight_lock:
            if self._inflight_tasks:
                return 100
        return 250

    def _schedule_event_poll(self) -> None:
        if self._closing:
            return
        delay_ms = self._next_event_poll_delay_ms()
        try:
            aid = self.root.after(delay_ms, self._on_event_poll)
        except tk.TclError:
            return
        self._poll_after_id = aid
        self._after_ids.add(aid)

    def _on_event_poll(self) -> None:
        if self._poll_after_id is not None:
            self._after_ids.discard(self._poll_after_id)
            self._poll_after_id = None
        if self._closing:
            return
        self.process_pending_events(max_events=EVENT_POLL_BATCH_LIMIT)
        self._schedule_event_poll()

    def shutdown(self) -> None:
        """Stop background workers, remove traces, destroy dialogs, and cancel Tk timers cleanly."""
        self._closing = True
        self._op_stop_event.set()
        if self._stop_event is not None:
            self._stop_event.set()
        if self._keep_alive_stop_event is not None:
            self._keep_alive_stop_event.set()
        if self._idle_guard_stop_event is not None:
            self._idle_guard_stop_event.set()
        for entry in list(self._debug_windows.values()):
            stop_evt = entry.get("stop_evt")
            if stop_evt is not None:
                stop_evt.set()
            stop_mon = entry.get("stop_monitor")
            if callable(stop_mon):
                try:
                    stop_mon()
                except tk.TclError:
                    pass
            else:
                perf_st = entry.get("perf_state")
                if isinstance(perf_st, dict):
                    m_evt = perf_st.get("stop_evt")
                    if m_evt is not None:
                        m_evt.set()
                    m_aid = perf_st.get("after_id")
                    if m_aid is not None:
                        try:
                            self.root.after_cancel(m_aid)
                        except tk.TclError:
                            pass
                        self._after_ids.discard(m_aid)
                        perf_st["after_id"] = None
        self._active_autorun_session = None
        self._flush_dirty_nb_states()
        self._drain_clipboard_waiters()

        if self._runner is not subprocess.run:
            for th in (
                self._grab_thread,
                self._keep_alive_thread,
                self._idle_guard_thread,
            ):
                if th is not None and th.is_alive():
                    th.join(timeout=1.0)

        self._cancel_cli_preview_refresh()
        if self._auto_regrab_after_id is not None:
            try:
                self.root.after_cancel(self._auto_regrab_after_id)
            except tk.TclError:
                pass
            self._after_ids.discard(self._auto_regrab_after_id)
            self._auto_regrab_after_id = None

        for aid in list(self._after_ids):
            try:
                self.root.after_cancel(aid)
            except tk.TclError:
                pass
        self._after_ids.clear()
        self._clock_after_id = None
        self._poll_after_id = None

        for var, tid in list(self._var_traces):
            try:
                var.trace_remove("write", tid)
            except tk.TclError:
                pass
        self._var_traces.clear()

        for dlg in list(self._open_dialogs):
            try:
                if dlg.winfo_exists():
                    dlg.destroy()
            except tk.TclError:
                pass
        self._open_dialogs.clear()
        self._file_dialogs.clear()
        self._debug_windows.clear()
        self._dialog_theme_updaters.clear()

        for tab in self._scrollable_tabs:
            tab._unbind_wheel()

        self._drain_clipboard_waiters()

        self._sessions.clear()
        self._session_started_at.clear()
        self._session_hardware.clear()
        self._log_entries.clear()
        with self._inflight_lock:
            self._inflight_tasks.clear()
        self._grab_thread = None
        self._keep_alive_thread = None
        self._idle_guard_thread = None
        self._stop_event = None
        self._keep_alive_stop_event = None
        self._idle_guard_stop_event = None

    def _on_close(self) -> None:
        self.shutdown()
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def launch_gui() -> int:
    """Launch the high-DPI Tkinter desktop console."""
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

    root = tk.Tk()
    ColabAutoApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(launch_gui())
