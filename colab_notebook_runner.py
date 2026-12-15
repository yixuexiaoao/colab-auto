#!/usr/bin/env python3
"""Automated notebook execution via `colab exec` (kernel) and browser Tampermonkey userscript.

All top-level imports belong to the Python standard library so helper functions
can be imported safely without circular imports or tkinter dependencies.
`colab_gpu_grabber` and `colab_grab_guard` are imported lazily when running commands.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import ast
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit
import urllib.request

AUTO_RUN_MODES: tuple[str, ...] = ("kernel", "browser_script", "both")

AUTO_RUN_MODE_LABELS: dict[str, str] = {
    "kernel": "内核直接执行 .ipynb（推荐，免插件）",
    "browser_script": "浏览器油猴脚本触发全部运行（网页 UI）",
    "both": "双重模式（内核执行 + 网页标记）",
}

AUTORUN_HASH_KEY = "colab_auto_run"

_BJT = timezone(timedelta(hours=8))
_COLAB_HOSTS = frozenset({"colab.research.google.com", "colab.sandbox.google.com"})
_DRIVE_FILE_D_RE = re.compile(r"^/file/d/([^/]+)")
_SKIP_CELL_MARKER_RE = re.compile(r"#\s*colab-auto\s*:\s*skip\b", re.IGNORECASE)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CELL_TITLE_RE = re.compile(r"^\s*#\s*@title\s+(.*)", re.MULTILINE)
_WHILE_TRUE_RE = re.compile(r"\bwhile\s+True\b")
_PUBLIC_URL_RE = re.compile(
    r"https://[a-zA-Z0-9-]+(?:\.trycloudflare\.com|\.ngrok-free\.app|\.ngrok\.io|\.gradio\.live)(?:/v1)?"
)
_SESSION_STATE_FILENAME = "session_notebook_states.json"
_SESSION_STATE_LOCK = threading.Lock()
_MAX_PERSISTED_LOG_LINES = 250
_SECRET_PARAM_RE = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD)", re.IGNORECASE)
_RAW_PARAM_TYPE_RE = re.compile(
    r"""["']?type["']?\s*:\s*["']?(?:raw|number|integer|slider)\b""",
    re.IGNORECASE,
)
_BOOL_PARAM_TYPE_RE = re.compile(
    r"""["']?type["']?\s*:\s*["']?boolean\b""",
    re.IGNORECASE,
)
_NB_OK_SUMMARY_RE = re.compile(
    r"__COLAB_NB_OK__:(\d+)/(\d+):skipped=(\d+):errors=(\d+)"
)
_TRANSIENT_EXEC_PATTERNS: tuple[str, ...] = (
    "502",
    "503",
    "504",
    "connection reset",
    "remote end closed",
    "kernel starting",
    "bad gateway",
)
_ILLEGAL_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WINDOWS_RESERVED_FILENAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _strip_path_quotes(raw: str | None) -> str:
    """Strip outer whitespace and a matching pair of single/double quotes."""
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        cleaned = cleaned[1:-1].strip()
    return cleaned


def _sanitize_temp_filename(name: str, fallback: str = "notebook.ipynb") -> str:
    """Sanitize a downloaded notebook filename for safe cross-platform temp file creation."""
    raw = name.strip() if isinstance(name, str) else ""
    cleaned = _ILLEGAL_FILENAME_CHARS_RE.sub("_", raw).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        cleaned = fallback

    stem, dot, ext = cleaned.rpartition(".")
    if not dot:
        stem, ext = cleaned, ""
    if stem.upper() in _WINDOWS_RESERVED_FILENAMES:
        stem = f"nb_{stem}"
    if len(stem) > 100:
        stem = stem[:100].rstrip(" .") or "notebook"
    if ext:
        ext = ext[:16]
        return f"{stem}.{ext}"
    return stem


def _normalize_temp_ipynb_name(name: str, fallback: str = "notebook.ipynb") -> str:
    """Sanitize temp filename and enforce lowercase `.ipynb` suffix for `colab exec -f`."""
    cleaned = _sanitize_temp_filename(name, fallback=fallback)
    if cleaned.lower().endswith(".ipynb"):
        return f"{cleaned[:-6]}.ipynb"
    return f"{cleaned}.ipynb"


def _now_bjt() -> datetime:
    return datetime.now(_BJT)


@dataclass(frozen=True)
class NotebookRunResult:
    """Result of executing a notebook or script on a Colab runtime session."""

    ok: bool
    mode: str
    source: str
    detail: str
    cells_hint: str = ""


def append_autorun_hash(url: str) -> str:
    """Idempotently append `colab_auto_run=1` to URL fragment without breaking query/hash."""
    if not isinstance(url, str):
        return ""
    stripped = url.strip()
    if not stripped:
        return ""

    parts = urlsplit(stripped)
    frag_parts = [item for item in parts.fragment.split("&") if item]
    found = False
    rebuilt: list[str] = []
    for item in frag_parts:
        key = item.split("=", 1)[0]
        if key == AUTORUN_HASH_KEY:
            if not found:
                rebuilt.append(f"{AUTORUN_HASH_KEY}=1")
                found = True
        else:
            rebuilt.append(item)
    if not found:
        rebuilt.append(f"{AUTORUN_HASH_KEY}=1")

    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, parts.query, "&".join(rebuilt))
    )


def strip_autorun_hash(url: str) -> str:
    """Remove `colab_auto_run` from URL fragment while preserving other query/hash parts."""
    if not isinstance(url, str):
        return ""
    stripped = url.strip()
    if not stripped:
        return ""

    parts = urlsplit(stripped)
    if not parts.fragment:
        return stripped
    kept = [
        item
        for item in parts.fragment.split("&")
        if item and item.split("=", 1)[0] != AUTORUN_HASH_KEY
    ]
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, parts.query, "&".join(kept))
    )


_AUTORUN_USERSCRIPT_PATH: Path = Path(__file__).resolve().parent / "colab_autorun.user.js"


def _write_text_atomic(dest_path: Path | str, content: str) -> Path:
    """Atomically write UTF-8 LF text to `dest_path` via temp file + `os.replace`."""
    target = Path(dest_path)
    target.parent.mkdir(parents=True, exist_ok=True)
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
            handle.write(content)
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
    return target


def build_colab_autorun_userscript() -> str:
    """Load the Tampermonkey/Violentmonkey `.user.js` auto-run & keep-alive script for Colab."""
    return _AUTORUN_USERSCRIPT_PATH.read_text(encoding="utf-8")


def export_autorun_userscript(dest_path: Path | str) -> Path:
    """Atomically write the Tampermonkey `.user.js` auto-run script to `dest_path`."""
    return _write_text_atomic(dest_path, build_colab_autorun_userscript())


def _resolve_github_raw_url(notebook_url: str) -> str | None:
    """Convert Colab GitHub or github.com `/blob/` URLs to `raw.githubusercontent.com` URLs."""
    if not isinstance(notebook_url, str) or not notebook_url.strip():
        return None
    parts = urlsplit(notebook_url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None

    host = parts.netloc.lower()
    segments = [seg for seg in parts.path.split("/") if seg]

    if host in _COLAB_HOSTS:
        if len(segments) >= 6 and segments[0] == "github" and segments[3] == "blob":
            org, repo = segments[1], segments[2]
            tail = "/".join(segments[4:])
            return f"https://raw.githubusercontent.com/{org}/{repo}/{tail}"
        return None

    if host in ("github.com", "www.github.com"):
        if len(segments) >= 5 and segments[2] == "blob":
            org, repo = segments[0], segments[1]
            tail = "/".join(segments[3:])
            return f"https://raw.githubusercontent.com/{org}/{repo}/{tail}"
        return None

    if host == "raw.githubusercontent.com" and len(segments) >= 4:
        return f"https://raw.githubusercontent.com/{'/'.join(segments)}"

    return None


def _resolve_gist_raw_url(notebook_url: str) -> str | None:
    """Convert Colab Gist or `gist.github.com` URLs to `gist.githubusercontent.com/.../raw`."""
    if not isinstance(notebook_url, str) or not notebook_url.strip():
        return None
    parts = urlsplit(notebook_url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None

    host = parts.netloc.lower()
    segments = [seg for seg in parts.path.split("/") if seg]

    if host in _COLAB_HOSTS:
        if len(segments) >= 3 and segments[0] == "gist":
            user, gist_id = segments[1], segments[2]
            return f"https://gist.githubusercontent.com/{user}/{gist_id}/raw"
        return None

    if host in ("gist.github.com", "www.gist.github.com"):
        if len(segments) >= 2:
            user, gist_id = segments[0], segments[1]
            return f"https://gist.githubusercontent.com/{user}/{gist_id}/raw"
        return None

    if host == "gist.githubusercontent.com" and len(segments) >= 3 and segments[2] == "raw":
        return f"https://gist.githubusercontent.com/{'/'.join(segments)}"

    return None


def _extract_drive_file_id(notebook_url: str) -> str | None:
    """Extract Google Drive file ID from Colab `/drive/<id>` or `drive.google.com` links."""
    if not isinstance(notebook_url, str) or not notebook_url.strip():
        return None
    parts = urlsplit(notebook_url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None

    host = parts.netloc.lower()
    path = parts.path or "/"
    segments = [seg for seg in path.split("/") if seg]

    if host in _COLAB_HOSTS:
        if len(segments) >= 2 and segments[0] == "drive" and segments[1] != "folders":
            return segments[1]
        for key, val in parse_qsl(parts.query, keep_blank_values=True):
            if key == "fileId" and val and not val.startswith(("http://", "https://", "/")):
                return val
        return None

    if host == "drive.google.com":
        match = _DRIVE_FILE_D_RE.match(path)
        if match:
            return match.group(1)
        if path.rstrip("/") in ("/open", "/uc"):
            for key, val in parse_qsl(parts.query, keep_blank_values=True):
                if key == "id" and val:
                    return val
    return None


def resolve_effective_drive_target(
    notebook_path: str | None,
    notebook_url: str | None,
) -> tuple[str | None, str | None]:
    """Return `(drive_url, drive_file_id)` when effective target resolves to a Google Drive link."""
    path_raw = _strip_path_quotes(notebook_path)
    url_raw = notebook_url.strip() if isinstance(notebook_url, str) else ""
    if path_raw.lower().startswith(("http://", "https://")):
        drive_id = _extract_drive_file_id(path_raw)
        return (path_raw, drive_id) if drive_id else (None, None)
    if path_raw:
        return (None, None)
    if url_raw:
        drive_id = _extract_drive_file_id(url_raw)
        return (url_raw, drive_id) if drive_id else (None, None)
    return (None, None)


def _download_notebook_to_temp(
    url: str,
    dest_file: Path,
    *,
    timeout: float = 30.0,
    headers: Mapping[str, str] | None = None,
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
    max_bytes: int = 10 * 1024 * 1024,
) -> tuple[bool, str]:
    """Bounded download of an `.ipynb` JSON document to `dest_file`."""
    req_headers = {"User-Agent": "colab-auto/1.0"}
    if headers:
        req_headers.update(dict(headers))
    req = urllib.request.Request(url, headers=req_headers)

    try:
        with urlopen_fn(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if status is None and hasattr(resp, "getcode"):
                status = resp.getcode()
            if isinstance(status, int) and status >= 400:
                return False, f"HTTP {status}"

            try:
                raw = resp.read(max_bytes + 1)
            except TypeError:
                raw = resp.read()
    except urllib.error.HTTPError as exc:
        close_fn = getattr(exc, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass
        return False, f"HTTP {exc.code}: {exc.reason}"
    except urllib.error.URLError as exc:
        return False, f"网络请求失败: {exc.reason}"
    except (TimeoutError, OSError) as exc:
        return False, f"下载异常: {exc}"

    if not isinstance(raw, (bytes, bytearray)):
        return False, "响应内容不是字节流"
    if len(raw) > max_bytes:
        return False, f"笔记本文件超过最大下载限制 ({max_bytes // (1024 * 1024)} MB)"

    try:
        text = bytes(raw).decode("utf-8-sig")
    except UnicodeDecodeError:
        return False, "响应内容不是有效的 UTF-8 文本"

    stripped = text.lstrip()
    lower_head = stripped[:256].lower()
    if lower_head.startswith("<!doctype") or lower_head.startswith("<html"):
        return False, "返回内容为 HTML 登录或权限提示页而非 .ipynb JSON"

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return False, f"响应不是合法 JSON ({exc.msg})"

    if not isinstance(data, dict) or not isinstance(data.get("cells"), list):
        return False, "JSON 缺少合法的 cells 列表，不是有效的 .ipynb 笔记本"

    safe_name = _sanitize_temp_filename(dest_file.name)
    target_file = dest_file.parent / safe_name
    try:
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_text(text, encoding="utf-8")
    except OSError as exc:
        return False, f"写入临时笔记本文件失败: {exc}"
    code_cells = sum(
        1 for c in data["cells"] if isinstance(c, dict) and c.get("cell_type") == "code"
    )
    return True, f"{len(data['cells'])} 个单元（含 {code_cells} 个代码单元）"


def _cell_source_text(cell: Mapping[str, Any]) -> str:
    """Normalize a notebook cell's `source` (str or list of lines) to a single string."""
    raw_src = cell.get("source", "")
    if isinstance(raw_src, list):
        return "".join(str(part) for part in raw_src)
    if isinstance(raw_src, str):
        return raw_src
    return str(raw_src) if raw_src is not None else ""


@dataclass(frozen=True)
class NotebookParamField:
    """Single `# @param` form control parsed from a Colab `.ipynb` code cell."""

    cell_index: int
    cell_title: str
    line_index: int
    name: str
    value: Any
    kind: str  # "dropdown" | "combo" | "boolean" | "string" | "raw"
    options: tuple[Any, ...] = ()
    is_raw: bool = False
    is_secret: bool = False
    comment: str = ""


@dataclass(frozen=True)
class NotebookCellPlan:
    """Execution plan entry for a single code cell in a `.ipynb` notebook."""

    cell_index: int
    title: str
    skipped: bool
    skip_reason: str = ""
    params: tuple[NotebookParamField, ...] = ()
    is_monitor_cell: bool = False


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", text or "")


def _parse_cell_params(cell_index: int, cell_title: str, src: str) -> list[NotebookParamField]:
    """Parse Colab `# @param` lines from a code cell's source."""
    fields: list[NotebookParamField] = []
    lines = src.splitlines()
    for line_idx, line in enumerate(lines):
        if "# @param" not in line:
            continue
        code_part, param_part = line.split("# @param", 1)
        if "=" not in code_part:
            continue
        lhs, rhs = code_part.split("=", 1)
        var_name = lhs.strip()
        if not var_name or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", var_name):
            continue
        try:
            val = ast.literal_eval(rhs.strip())
        except Exception:
            val = rhs.strip()

        spec = param_part.strip()
        # 兼容同行尾注：截断非字符串内的次级 `#` 注释
        comment_hint = ""
        if line_idx > 0:
            prev_line = lines[line_idx - 1].strip()
            if prev_line.startswith("#") and not prev_line.startswith("# @"):
                comment_hint = prev_line.lstrip("#").strip()

        kind = "string"
        options: tuple[Any, ...] = ()
        is_raw = False
        if spec.startswith("["):
            # 提取 JSON 选项数组
            depth = 0
            in_str = False
            esc = False
            end_pos = -1
            for ci, ch in enumerate(spec):
                if esc:
                    esc = False
                    continue
                if ch == "\\" and in_str:
                    esc = True
                elif ch == '"':
                    in_str = not in_str
                elif not in_str:
                    if ch == "[":
                        depth += 1
                    elif ch == "]":
                        depth -= 1
                        if depth == 0:
                            end_pos = ci
                            break
            if end_pos > 0:
                arr_txt = spec[: end_pos + 1]
                tail_txt = spec[end_pos + 1 :].strip()
                try:
                    parsed_opts = json.loads(arr_txt)
                    if isinstance(parsed_opts, list):
                        options = tuple(parsed_opts)
                except Exception:
                    options = ()
                is_raw = bool(_RAW_PARAM_TYPE_RE.search(tail_txt))
                kind = "combo" if "allow-input" in tail_txt else "dropdown"
        elif _BOOL_PARAM_TYPE_RE.search(spec):
            kind = "boolean"
        elif _RAW_PARAM_TYPE_RE.search(spec):
            kind = "raw"
            is_raw = True
        else:
            kind = "string"

        is_secret = bool(_SECRET_PARAM_RE.search(var_name))
        fields.append(
            NotebookParamField(
                cell_index=cell_index,
                cell_title=cell_title,
                line_index=line_idx,
                name=var_name,
                value=val,
                kind=kind,
                options=options,
                is_raw=is_raw,
                is_secret=is_secret,
                comment=comment_hint,
            )
        )
    return fields


def _is_raw_param_spec(spec: str) -> bool:
    """Return True if a Colab `# @param` spec represents a raw/numeric expression."""
    clean = spec.strip()
    if clean.startswith("["):
        depth = 0
        in_str = False
        esc = False
        end_pos = -1
        for ci, ch in enumerate(clean):
            if esc:
                esc = False
                continue
            if ch == "\\" and in_str:
                esc = True
            elif ch == '"':
                in_str = not in_str
            elif not in_str:
                if ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                    if depth == 0:
                        end_pos = ci
                        break
        if end_pos > 0:
            return bool(_RAW_PARAM_TYPE_RE.search(clean[end_pos + 1 :]))
    if _BOOL_PARAM_TYPE_RE.search(clean):
        return False
    return bool(_RAW_PARAM_TYPE_RE.search(clean))


def _prune_session_nb_states(
    states: dict[str, dict[str, Any]],
    max_sessions: int = 30,
) -> dict[str, dict[str, Any]]:
    """Keep at most `max_sessions` most recently updated persisted session entries."""
    if len(states) <= max_sessions:
        return states
    ordered = sorted(
        states.items(),
        key=lambda kv: str(kv[1].get("updated_at") or ""),
        reverse=True,
    )[:max_sessions]
    return dict(ordered)


def apply_session_nb_log_line(
    cur: Mapping[str, Any] | None,
    level: str,
    line: str,
) -> dict[str, Any]:
    """Pure in-memory update of a session's notebook status/logs from one log line."""
    updated = dict(cur or {})
    logs = list(updated.get("logs") or [])
    for sub in (line.splitlines() or [""]):
        if sub.strip():
            logs.append([level.upper(), sub])
    if len(logs) > _MAX_PERSISTED_LOG_LINES:
        logs = logs[-_MAX_PERSISTED_LOG_LINES:]
    updated["logs"] = logs
    m_url = _PUBLIC_URL_RE.search(line)
    if m_url:
        u = m_url.group(0).rstrip("/")
        updated["public_url"] = u if u.endswith("/v1") else f"{u}/v1"
    if "笔记自动运行完成" in line or "本地 .ipynb 执行成功" in line or "内核直接执行完成" in line:
        updated["status"] = "ready"
        updated["status_text"] = "🟢 服务在线" if updated.get("public_url") else "✅ 执行完成"
    elif (
        "本地 .ipynb 执行失败" in line
        or "自动执行笔记本超时" in line
        or "内核调试执行未完成" in line
        or "笔记自动运行未成功" in line
    ):
        updated["status"] = "error"
        updated["status_text"] = "❌ 上次执行异常"
    elif "正在隔离临时副本并执行" in line or "[colab] Executing cell" in line:
        updated["status"] = "running"
        updated["status_text"] = "⚡ 执行中..."
    updated["updated_at"] = _now_bjt().strftime("%Y-%m-%d %H:%M:%S")
    return updated


def default_session_nb_state_path(base_dir: Path | str | None = None) -> Path:
    root = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parent
    return root / _SESSION_STATE_FILENAME


def load_session_nb_states(store_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    p = Path(store_path) if store_path is not None else default_session_nb_state_path()
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        pass
    return {}


def _write_session_nb_states(states: Mapping[str, dict[str, Any]], store_path: Path | str | None = None) -> None:
    p = Path(store_path) if store_path is not None else default_session_nb_state_path()
    try:
        _write_text_atomic(p, json.dumps(states, ensure_ascii=False, indent=2))
    except OSError:
        pass


def save_session_nb_state(
    session_name: str,
    patch: Mapping[str, Any],
    *,
    store_path: Path | str | None = None,
) -> dict[str, Any]:
    """Merge `patch` into persisted notebook status for `session_name` and save atomically."""
    sess = (session_name or "").strip()
    if not sess or sess == "?":
        return {}
    with _SESSION_STATE_LOCK:
        states = load_session_nb_states(store_path)
        cur = dict(states.get(sess) or {})
        for k, v in patch.items():
            if v is not None:
                cur[k] = v
        cur["updated_at"] = _now_bjt().strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(cur.get("logs"), list) and len(cur["logs"]) > _MAX_PERSISTED_LOG_LINES:
            cur["logs"] = cur["logs"][-_MAX_PERSISTED_LOG_LINES:]
        states[sess] = cur
        states = _prune_session_nb_states(states)
        _write_session_nb_states(states, store_path)
        return cur


def append_session_nb_log(
    session_name: str,
    level: str,
    line: str,
    *,
    store_path: Path | str | None = None,
) -> dict[str, Any]:
    """Append a log line to `session_name`'s persisted history and auto-extract public API URL / status."""
    sess = (session_name or "").strip()
    if not sess or sess == "?":
        return {}
    with _SESSION_STATE_LOCK:
        states = load_session_nb_states(store_path)
        cur = apply_session_nb_log_line(states.get(sess), level, line)
        states[sess] = cur
        states = _prune_session_nb_states(states)
        _write_session_nb_states(states, store_path)
        return cur


def _build_remote_runtime_snapshot_code() -> str:
    """Tiny read-only Python probe executed on an IDLE Colab VM to inspect Strata/vLLM service & logs."""
    return (
        "def _colab_auto_snapshot():\n"
        "    import glob, json, os, urllib.request\n"
        "    _out = {'service': None, 'service_online': False, 'public_url': '', 'preset_id': '', "
        "'drafting': '', 'model_id': '', 'gpu': '', 'recent_logs': []}\n"
        "    try:\n"
        "        with os.popen('nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits 2>/dev/null') as _np:\n"
        "            _raw = _np.read().strip()\n"
        "        if _raw:\n"
        "            _g, _u, _mu, _mt = [x.strip() for x in _raw.splitlines()[0].split(',')]\n"
        "            _out['gpu'] = f'{_g} | 显存 {float(_mu)/1024:.1f}/{float(_mt)/1024:.1f} GB | 利用率 {_u}%'\n"
        "    except Exception:\n"
        "        pass\n"
        "    for _sf, _svc in (('/tmp/strata_qwen4_state.json', 'Strata'), ('/tmp/vllm_qwen4_state.json', 'vLLM')):\n"
        "        if os.path.isfile(_sf):\n"
        "            try:\n"
        "                with open(_sf, encoding='utf-8') as _f:\n"
        "                    _st = json.load(_f)\n"
        "                _out['service'] = _svc\n"
        "                _pub = (_st.get('public_url') or '').rstrip('/')\n"
        "                if _pub:\n"
        "                    _out['public_url'] = _pub if _pub.endswith('/v1') else (_pub + '/v1')\n"
        "                _out['drafting'] = str(_st.get('drafting') or _st.get('mtp_desc') or '')\n"
        "                _out['model_id'] = str(_st.get('model_id') or _st.get('served_model') or '')\n"
        "                _port = int(_st.get('internal_port') or _st.get('port') or 18088)\n"
        "                _key = _st.get('upstream_api_key') or _st.get('api_key') or ''\n"
        "                try:\n"
        "                    _hdr = {'Authorization': f'Bearer {_key}'} if _key else {}\n"
        "                    with urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{_port}/v1/models', headers=_hdr), timeout=2.0) as _r:\n"
        "                        _out['service_online'] = (_r.status == 200)\n"
        "                except Exception:\n"
        "                    pass\n"
        "                break\n"
        "            except Exception:\n"
        "                pass\n"
        "    if os.path.isfile('/tmp/strata_qwen4_active_profile.json'):\n"
        "        try:\n"
        "            with open('/tmp/strata_qwen4_active_profile.json', encoding='utf-8') as _pf_fp:\n"
        "                _pf = json.load(_pf_fp)\n"
        "            _out['preset_id'] = str(_pf.get('preset_id') or '')\n"
        "        except Exception:\n"
        "            pass\n"
        "    if not _out['public_url']:\n"
        "        for _pat in ('~/.local/state/strata/launch/*.tunnel.json', '~/.local/share/strata/*.tunnel.json'):\n"
        "            for _tf in sorted(glob.glob(os.path.expanduser(_pat)), key=os.path.getmtime, reverse=True):\n"
        "                try:\n"
        "                    with open(_tf, encoding='utf-8') as _tf_fp:\n"
        "                        _u = (json.load(_tf_fp).get('url') or '').rstrip('/')\n"
        "                    if _u:\n"
        "                        _out['public_url'] = _u + '/v1'\n"
        "                        break\n"
        "                except Exception:\n"
        "                    pass\n"
        "    for _lp in sorted(glob.glob(os.path.expanduser('~/.local/state/strata/launch/*.engine.log')) + glob.glob('/tmp/strata_hot_gateway.log'), key=os.path.getmtime, reverse=True)[:1]:\n"
        "        try:\n"
        "            with open(_lp, 'rb') as _lf:\n"
        "                _lf.seek(0, os.SEEK_END)\n"
        "                _sz = _lf.tell()\n"
        "                _lf.seek(max(0, _sz - 65536))\n"
        "                _chunk = _lf.read().decode('utf-8', errors='replace')\n"
        "            _out['recent_logs'] = [ln.rstrip() for ln in _chunk.splitlines()[-15:] if ln.strip()]\n"
        "        except Exception:\n"
        "            pass\n"
        "    print('__COLAB_NB_SNAPSHOT__:' + json.dumps(_out, ensure_ascii=False))\n"
        "try:\n"
        "    _colab_auto_snapshot()\n"
        "finally:\n"
        "    del _colab_auto_snapshot\n"
    )


def probe_session_notebook_state(
    colab_bin: str | None,
    session_name: str,
    env: Mapping[str, str],
    global_opts: Any = None,
    *,
    store_path: Path | str | None = None,
    include_cli_history: bool = True,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: Any = None,
) -> dict[str, Any]:
    """Probe live kernel state (`IDLE`/`BUSY`/`NOT_FOUND`), remote Strata/vLLM runtime, and persisted history."""
    import colab_auto_ops as ops
    import colab_grab_guard as guard
    import colab_gpu_grabber as grabber

    sess = (session_name or "").strip()
    persisted = load_session_nb_states(store_path).get(sess) or {}
    result: dict[str, Any] = {
        "session_name": sess,
        "kernel_state": "UNKNOWN",
        "status": persisted.get("status") or "idle",
        "status_text": persisted.get("status_text") or "⚪ 尚未运行",
        "public_url": persisted.get("public_url") or "",
        "preset_id": persisted.get("preset_id") or "",
        "drafting": persisted.get("drafting") or "",
        "model_id": persisted.get("model_id") or "",
        "service": persisted.get("service") or "",
        "service_online": False,
        "gpu": persisted.get("gpu") or "",
        "logs": list(persisted.get("logs") or []),
        "remote_logs": [],
        "cli_history_lines": [],
        "detail": "",
        "updated_at": _now_bjt().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if not sess or sess == "?" or not colab_bin:
        return result

    # 1. 快路径探测内核状态 (IDLE / BUSY / NOT_FOUND)，绝不阻塞 BUSY 内核
    try:
        health = ops.probe_session_health(
            colab_bin,
            sess,
            env,
            global_opts,
            prefer_proxy=True,
            timeout=15.0,
            runner=runner,
            stop_event=stop_event,
        )
        k_state = str(getattr(health, "kernel_status", "") or "").upper()
        if not k_state:
            k_state = "IDLE" if getattr(health, "status_ok", False) else "UNKNOWN"
        result["kernel_state"] = k_state
        result["detail"] = str(getattr(health, "detail", "") or "")
    except Exception as exc:
        result["detail"] = f"内核探活异常: {exc}"

    # 2. 若本地持久化日志较少且会话仍可用，尝试从 colab log 恢复历史执行记录
    if (
        include_cli_history
        and len(result["logs"]) < 5
        and result["kernel_state"] not in ("NOT_FOUND", "AUTH_ERROR", "CANCELLED")
        and not (stop_event is not None and stop_event.is_set())
    ):
        try:
            with tempfile.TemporaryDirectory(prefix="colab_hist_") as td:
                hist_file = Path(td) / "history.txt"
                ok_h, _msg_h = ops.export_session_log(
                    colab_bin,
                    sess,
                    hist_file,
                    env,
                    global_opts,
                    lines=12,
                    timeout=12.0,
                    runner=runner,
                    stop_event=stop_event,
                )
                if ok_h and hist_file.is_file():
                    raw_h = hist_file.read_text(encoding="utf-8", errors="replace")
                    h_lines = [
                        cleaned
                        for ln in raw_h.splitlines()
                        for cleaned in (_strip_ansi(ln).rstrip(),)
                        if cleaned.strip() and not grabber.is_colab_update_banner_line(cleaned)
                    ][-60:]
                    result["cli_history_lines"] = h_lines
                    for ln in h_lines:
                        m_u = _PUBLIC_URL_RE.search(ln)
                        if m_u and not result["public_url"]:
                            u = m_u.group(0).rstrip("/")
                            result["public_url"] = u if u.endswith("/v1") else f"{u}/v1"
        except Exception:
            pass

    # 3. 按内核状态分支处理
    if result["kernel_state"] == "NOT_FOUND":
        result["status"] = "stopped"
        result["status_text"] = "🔴 会话已失效"
    elif result["kernel_state"] == "BUSY":
        result["status"] = "running"
        result["status_text"] = "⚡ 远端内核执行中 (BUSY)"
    elif result["kernel_state"] == "IDLE":
        # 仅在内核 IDLE 时发一条 1 秒只读探活，获取 Strata/vLLM 服务、公网 URL、模板与显存
        try:
            cmd = grabber.build_colab_cmd(colab_bin, ["exec", "-s", sess, "--timeout", "15"], global_opts)
            snap_code = _build_remote_runtime_snapshot_code()
            if runner is subprocess.run:
                proc = guard.run_subprocess_managed(
                    cmd,
                    env=env,
                    timeout=20.0,
                    input_text=snap_code,
                    creationflags=grabber._subprocess_creationflags(subprocess.run),
                    stop_event=stop_event,
                )
            else:
                proc = runner(cmd, env=dict(env), input=snap_code, capture_output=True, text=True, timeout=20.0)
            combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
            for ln in combined.splitlines():
                if "__COLAB_NB_SNAPSHOT__:" in ln:
                    raw_j = ln.split("__COLAB_NB_SNAPSHOT__:", 1)[1].strip()
                    snap = json.loads(raw_j)
                    if isinstance(snap, dict):
                        if snap.get("public_url"):
                            result["public_url"] = str(snap["public_url"])
                        if snap.get("preset_id"):
                            result["preset_id"] = str(snap["preset_id"])
                        if snap.get("drafting"):
                            result["drafting"] = str(snap["drafting"])
                        if snap.get("model_id"):
                            result["model_id"] = str(snap["model_id"])
                        if snap.get("service"):
                            result["service"] = str(snap["service"])
                        if snap.get("gpu"):
                            result["gpu"] = str(snap["gpu"])
                        result["service_online"] = bool(snap.get("service_online"))
                        if isinstance(snap.get("recent_logs"), list):
                            result["remote_logs"] = [str(x) for x in snap["recent_logs"]]
                    break
        except Exception:
            pass

        if result["service_online"]:
            svc_tag = result["service"] or "推理服务"
            result["status"] = "ready"
            result["status_text"] = f"🟢 {svc_tag} 在线就绪"
        elif result["logs"] or result["cli_history_lines"]:
            if result["status"] not in ("ready", "error"):
                result["status"] = "idle"
                result["status_text"] = "🟢 内核空闲 (已有运行记录)"
        else:
            result["status"] = "idle"
            result["status_text"] = "⚪ 空闲 (尚未运行笔记)"

    # 回写最新探活摘要到本地状态缓存，下次秒级展示
    save_session_nb_state(
        sess,
        {
            "status": result["status"],
            "status_text": result["status_text"],
            "public_url": result["public_url"],
            "preset_id": result["preset_id"],
            "drafting": result["drafting"],
            "model_id": result["model_id"],
            "service": result["service"],
            "gpu": result["gpu"],
        },
        store_path=store_path,
    )
    return result


def _is_monitor_dashboard_cell(title: str, src: str) -> bool:
    """Return True if a notebook cell is a live infinite-loop monitoring dashboard."""
    title_txt = title if isinstance(title, str) else ""
    src_txt = src if isinstance(src, str) else ""
    if not src_txt.strip() and not title_txt.strip():
        return False

    tree: ast.AST | None = None
    try:
        tree = ast.parse(src_txt)
    except SyntaxError:
        sanitized_lines: list[str] = []
        for ln in src_txt.splitlines():
            stripped = ln.lstrip()
            if stripped.startswith(("!", "%")):
                indent = ln[: len(ln) - len(stripped)]
                sanitized_lines.append(f"{indent}pass")
            else:
                sanitized_lines.append(ln)
        try:
            tree = ast.parse("\n".join(sanitized_lines))
        except SyntaxError:
            tree = None

    has_while_true = False
    has_monitor_loop = False
    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, ast.While) and isinstance(node.test, ast.Constant) and node.test.value is True:
                has_while_true = True
                loop_src = ast.unparse(node)
                if "display(HTML" in loop_src or "clear_output" in loop_src:
                    has_monitor_loop = True
                    break
    else:
        has_while_true = bool(_WHILE_TRUE_RE.search(src_txt))
        has_monitor_loop = has_while_true and ("display(HTML" in src_txt or "clear_output" in src_txt)

    if has_monitor_loop:
        return True
    if ("监控" in title_txt or "看板" in title_txt) and (
        "REFRESH_INTERVAL" in src_txt or has_while_true
    ):
        return True
    return False


def _build_remote_perf_metrics_code() -> str:
    """Generate a lightweight, read-only Python probe for live Strata/vLLM & GPU/Host metrics."""
    return (
        "def _colab_auto_perf_collect():\n"
        "    import glob, json, math, os, subprocess, time, urllib.request\n"
        "    def _sf(v, d=0.0):\n"
        "        try:\n"
        "            s = '' if v is None else str(v).strip()\n"
        "            if not s or s.upper() in ('N/A', '[N/A]', '[NOT SUPPORTED]', 'NOT SUPPORTED', 'NONE', '-'):\n"
        "                return d\n"
        "            x = float(s)\n"
        "            return x if math.isfinite(x) else d\n"
        "        except Exception:\n"
        "            return d\n"
        "    def _si(v, d=0):\n"
        "        try:\n"
        "            return d if v is None else int(float(v))\n"
        "        except Exception:\n"
        "            return d\n"
        "    _out = {\n"
        "        'service': '', 'service_online': False, 'engine_state': 'offline',\n"
        "        'strata_tag': '', 'public_url': '', 'openai_url': '', 'model_id': '',\n"
        "        'profile': {\n"
        "            'preset_id': '', 'override_mode': '', 'a100_profile': '',\n"
        "            'drafting': '', 'kv': '', 'kv_full_hbm': False,\n"
        "            'prefill_chunk': 0, 'ple_io': '', 'reasoning_effort': '', 'temperature': None,\n"
        "        },\n"
        "        'inference': {\n"
        "            'recent_decode_tok_s': 0.0, 'recent_ttft_ms': 0.0,\n"
        "            'total_reqs': 0, 'total_prompt_tokens': 0, 'total_output_tokens': 0, 'total_tokens': 0,\n"
        "            'drafts_offered': 0, 'drafts_accepted': 0, 'draft_rate_pct': 0.0, 'conv_cache_mib': 0,\n"
        "        },\n"
        "        'gpu': {\n"
        "            'name': 'N/A', 'util_pct': 0.0, 'mem_used_gb': 0.0, 'mem_total_gb': 0.0,\n"
        "            'mem_pct': 0.0, 'temp_c': 0.0, 'power_draw_w': 0.0, 'power_limit_w': 0.0,\n"
        "        },\n"
        "        'host': {'cpu_pct': 0.0, 'ram_used_gb': 0.0, 'ram_total_gb': 0.0, 'ram_pct': 0.0},\n"
        "    }\n"
        "    try:\n"
        "        _rg = subprocess.run(\n"
        "            ['nvidia-smi', '--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit', '--format=csv,noheader,nounits'],\n"
        "            capture_output=True, text=True, timeout=4.0,\n"
        "        )\n"
        "        _raw_g = (_rg.stdout or '').strip() if _rg.returncode == 0 else ''\n"
        "        if _raw_g:\n"
        "            _first_line = _raw_g.splitlines()[0].strip()\n"
        "            _parts = [x.strip() for x in _first_line.split(',')]\n"
        "            if len(_parts) >= 7:\n"
        "                _gname = ', '.join(_parts[:-6]).strip() or 'N/A'\n"
        "                _u, _mu, _mt, _tp, _pd, _pl = _parts[-6:]\n"
        "                _mu_mib = _sf(_mu)\n"
        "                _mt_mib = _sf(_mt)\n"
        "                _out['gpu'] = {\n"
        "                    'name': _gname,\n"
        "                    'util_pct': round(_sf(_u), 1),\n"
        "                    'mem_used_gb': round(_mu_mib / 1024.0, 2),\n"
        "                    'mem_total_gb': round(_mt_mib / 1024.0, 2),\n"
        "                    'mem_pct': round((_mu_mib / _mt_mib * 100.0) if _mt_mib > 0 else 0.0, 1),\n"
        "                    'temp_c': round(_sf(_tp), 1),\n"
        "                    'power_draw_w': round(_sf(_pd), 1),\n"
        "                    'power_limit_w': round(_sf(_pl), 1),\n"
        "                }\n"
        "    except Exception:\n"
        "        pass\n"
        "    _got_cpu = False\n"
        "    _got_ram = False\n"
        "    try:\n"
        "        import psutil\n"
        "        _out['host']['cpu_pct'] = round(float(psutil.cpu_percent(interval=0.05)), 1)\n"
        "        _got_cpu = True\n"
        "        _vm = psutil.virtual_memory()\n"
        "        _out['host']['ram_used_gb'] = round(_vm.used / (1024.0 ** 3), 2)\n"
        "        _out['host']['ram_total_gb'] = round(_vm.total / (1024.0 ** 3), 2)\n"
        "        _out['host']['ram_pct'] = round(float(_vm.percent), 1)\n"
        "        _got_ram = True\n"
        "    except Exception:\n"
        "        pass\n"
        "    if not _got_ram and os.path.isfile('/proc/meminfo'):\n"
        "        try:\n"
        "            _mi = {}\n"
        "            with open('/proc/meminfo', encoding='utf-8', errors='replace') as _mf:\n"
        "                for _ln in _mf:\n"
        "                    if ':' in _ln:\n"
        "                        _k, _v = _ln.split(':', 1)\n"
        "                        _toks = _v.strip().split()\n"
        "                        if _toks:\n"
        "                            _mi[_k.strip()] = float(_toks[0])\n"
        "            _tot_kb = _mi.get('MemTotal', 0.0)\n"
        "            _avail_kb = _mi.get('MemAvailable')\n"
        "            if _avail_kb is None:\n"
        "                _avail_kb = _mi.get('MemFree', 0.0) + _mi.get('Buffers', 0.0) + _mi.get('Cached', 0.0)\n"
        "            _used_kb = max(0.0, _tot_kb - _avail_kb)\n"
        "            _out['host']['ram_total_gb'] = round(_tot_kb / (1024.0 * 1024.0), 2)\n"
        "            _out['host']['ram_used_gb'] = round(_used_kb / (1024.0 * 1024.0), 2)\n"
        "            _out['host']['ram_pct'] = round((_used_kb / _tot_kb * 100.0) if _tot_kb > 0 else 0.0, 1)\n"
        "        except Exception:\n"
        "            pass\n"
        "    if not _got_cpu:\n"
        "        try:\n"
        "            if os.path.isfile('/proc/stat'):\n"
        "                def _read_cpu_stat():\n"
        "                    with open('/proc/stat', encoding='utf-8', errors='replace') as _cf:\n"
        "                        for _ln in _cf:\n"
        "                            if _ln.startswith('cpu '):\n"
        "                                _vals = [int(x) for x in _ln.split()[1:]]\n"
        "                                _idle = _vals[3] + (_vals[4] if len(_vals) > 4 else 0)\n"
        "                                return sum(_vals), _idle\n"
        "                    return 0, 0\n"
        "                _t1, _i1 = _read_cpu_stat()\n"
        "                time.sleep(0.05)\n"
        "                _t2, _i2 = _read_cpu_stat()\n"
        "                _dt = _t2 - _t1\n"
        "                _di = _i2 - _i1\n"
        "                if _dt > 0:\n"
        "                    _out['host']['cpu_pct'] = round(max(0.0, min(100.0, (_dt - _di) / _dt * 100.0)), 1)\n"
        "                    _got_cpu = True\n"
        "            if not _got_cpu and os.path.isfile('/proc/loadavg'):\n"
        "                with open('/proc/loadavg', encoding='utf-8', errors='replace') as _lf:\n"
        "                    _l1 = float(_lf.read().split()[0])\n"
        "                _ncpu = os.cpu_count() or 1\n"
        "                _out['host']['cpu_pct'] = round(max(0.0, min(100.0, _l1 / _ncpu * 100.0)), 1)\n"
        "        except Exception:\n"
        "            pass\n"
        "    _int_port = 18088\n"
        "    _gw_port = 8088\n"
        "    _up_key = ''\n"
        "    for _sf_path, _svc_name in (('/tmp/strata_qwen4_state.json', 'Strata'), ('/tmp/vllm_qwen4_state.json', 'vLLM')):\n"
        "        if os.path.isfile(_sf_path):\n"
        "            try:\n"
        "                with open(_sf_path, encoding='utf-8') as _f:\n"
        "                    _st = json.load(_f)\n"
        "                if isinstance(_st, dict):\n"
        "                    _out['service'] = _svc_name\n"
        "                    _out['strata_tag'] = str(_st.get('strata_tag') or '')\n"
        "                    _pub = str(_st.get('public_url') or '').strip()\n"
        "                    if _pub:\n"
        "                        _out['public_url'] = _pub\n"
        "                    _out['model_id'] = str(_st.get('model_id') or _st.get('served_model') or '')\n"
        "                    _out['profile']['a100_profile'] = str(_st.get('a100_profile') or '')\n"
        "                    _out['profile']['drafting'] = str(_st.get('drafting') or _st.get('mtp_desc') or '')\n"
        "                    _out['profile']['kv'] = str(_st.get('kv') or _st.get('kv_cache_dtype') or '')\n"
        "                    _out['profile']['kv_full_hbm'] = bool(_st.get('kv_full_hbm', False))\n"
        "                    _out['profile']['prefill_chunk'] = _si(_st.get('prefill_chunk'), 0)\n"
        "                    _out['profile']['ple_io'] = str(_st.get('ple_io') or '')\n"
        "                    _int_port = _si(_st.get('internal_port') or _st.get('port'), 18088) or 18088\n"
        "                    _gw_port = _si(_st.get('gateway_port'), 8088) or 8088\n"
        "                    _up_key = str(_st.get('upstream_api_key') or _st.get('api_key') or '').strip()\n"
        "                    break\n"
        "            except Exception:\n"
        "                pass\n"
        "    if not _out['public_url']:\n"
        "        for _pat in ('~/.local/state/strata/launch/*.tunnel.json', '~/.local/share/strata/*.tunnel.json'):\n"
        "            for _tf in sorted(glob.glob(os.path.expanduser(_pat)), key=os.path.getmtime, reverse=True):\n"
        "                try:\n"
        "                    with open(_tf, encoding='utf-8') as _tf_fp:\n"
        "                        _td = json.load(_tf_fp)\n"
        "                    if isinstance(_td, dict):\n"
        "                        _tu = str(_td.get('url') or _td.get('public_url') or '').strip()\n"
        "                        if _tu:\n"
        "                            _out['public_url'] = _tu\n"
        "                            break\n"
        "                except Exception:\n"
        "                    pass\n"
        "            if _out['public_url']:\n"
        "                break\n"
        "    _pub_clean = _out['public_url'].strip()\n"
        "    if _pub_clean:\n"
        "        _pub_no_slash = _pub_clean.rstrip('/')\n"
        "        _out['openai_url'] = _pub_clean if _pub_no_slash.endswith('/v1') else (_pub_no_slash + '/v1')\n"
        "    try:\n"
        "        _m_hdrs = {'Authorization': f'Bearer {_up_key}'} if _up_key else {}\n"
        "        _m_req = urllib.request.Request(f'http://127.0.0.1:{_int_port}/metrics', headers=_m_hdrs)\n"
        "        with urllib.request.urlopen(_m_req, timeout=2.0) as _mr:\n"
        "            _st_m = json.loads(_mr.read().decode('utf-8', errors='replace'))\n"
        "        if isinstance(_st_m, dict) and 'engine' in _st_m and 'error' not in _st_m:\n"
        "            _out['service_online'] = True\n"
        "            if not _out['service']:\n"
        "                _out['service'] = 'Strata'\n"
        "            _eng = _st_m.get('engine') if isinstance(_st_m.get('engine'), dict) else {}\n"
        "            _live = _st_m.get('live') if isinstance(_st_m.get('live'), dict) else {}\n"
        "            _reqs = _st_m.get('requests') if isinstance(_st_m.get('requests'), list) else []\n"
        "            _req_items = [_r for _r in _reqs if isinstance(_r, dict)]\n"
        "            _tp = sum(_si(_r.get('prompt_tokens')) for _r in _req_items)\n"
        "            _to = sum(_si(_r.get('output_tokens')) for _r in _req_items)\n"
        "            _doff = sum(_si(_r.get('drafts_offered')) for _r in _req_items)\n"
        "            _dacc = sum(_si(_r.get('drafts_accepted')) for _r in _req_items)\n"
        "            _latest = _req_items[0] if _req_items else {}\n"
        "            _live_st = str(_live.get('state', 'idle') or 'idle').strip().lower()\n"
        "            _out['engine_state'] = 'idle' if _live_st == 'idle' else 'inferring'\n"
        "            _out['inference'] = {\n"
        "                'recent_decode_tok_s': round(_sf(_latest.get('decode_tok_s')), 2),\n"
        "                'recent_ttft_ms': round(_sf(_latest.get('prompt_ms')), 1),\n"
        "                'total_reqs': len(_req_items),\n"
        "                'total_prompt_tokens': _tp,\n"
        "                'total_output_tokens': _to,\n"
        "                'total_tokens': _tp + _to,\n"
        "                'drafts_offered': _doff,\n"
        "                'drafts_accepted': _dacc,\n"
        "                'draft_rate_pct': round((_dacc / _doff * 100.0) if _doff > 0 else 0.0, 1),\n"
        "                'conv_cache_mib': _si(_eng.get('conversation_cache_mib')),\n"
        "            }\n"
        "    except Exception:\n"
        "        pass\n"
        "    _prof = {}\n"
        "    try:\n"
        "        with urllib.request.urlopen(f'http://127.0.0.1:{_gw_port}/_strata_profile', timeout=1.5) as _pr:\n"
        "            _pj = json.loads(_pr.read().decode('utf-8', errors='replace'))\n"
        "            if isinstance(_pj, dict):\n"
        "                _prof = _pj\n"
        "    except Exception:\n"
        "        _prof = {}\n"
        "    if not _prof.get('preset_id') and os.path.isfile('/tmp/strata_qwen4_active_profile.json'):\n"
        "        try:\n"
        "            with open('/tmp/strata_qwen4_active_profile.json', encoding='utf-8') as _apf:\n"
        "                _pj2 = json.load(_apf)\n"
        "            if isinstance(_pj2, dict):\n"
        "                _prof = _pj2\n"
        "        except Exception:\n"
        "            pass\n"
        "    if isinstance(_prof, dict) and _prof:\n"
        "        _out['profile']['preset_id'] = str(_prof.get('preset_id') or _out['profile']['preset_id'])\n"
        "        _out['profile']['override_mode'] = str(_prof.get('override_mode') or _out['profile']['override_mode'])\n"
        "        _peng = _prof.get('engine') if isinstance(_prof.get('engine'), dict) else {}\n"
        "        if _peng:\n"
        "            if not _out['profile']['a100_profile']:\n"
        "                _out['profile']['a100_profile'] = str(_peng.get('a100_profile') or '')\n"
        "            if not _out['profile']['drafting']:\n"
        "                _out['profile']['drafting'] = str(_peng.get('drafting') or '')\n"
        "            if not _out['profile']['kv']:\n"
        "                _out['profile']['kv'] = str(_peng.get('kv') or '')\n"
        "            if not _out['profile']['kv_full_hbm']:\n"
        "                _out['profile']['kv_full_hbm'] = bool(_peng.get('kv_full_hbm', False))\n"
        "            if not _out['profile']['prefill_chunk']:\n"
        "                _out['profile']['prefill_chunk'] = _si(_peng.get('prefill_chunk'), 0)\n"
        "            if not _out['profile']['ple_io']:\n"
        "                _out['profile']['ple_io'] = str(_peng.get('ple_io') or '')\n"
        "        _pp = _prof.get('params') if isinstance(_prof.get('params'), dict) else {}\n"
        "        if _pp:\n"
        "            _out['profile']['reasoning_effort'] = str(_pp.get('reasoning_effort') or '')\n"
        "            if _pp.get('temperature') is not None:\n"
        "                _out['profile']['temperature'] = _sf(_pp.get('temperature'))\n"
        "        if not _out['model_id'] and _prof.get('upstream_model_id'):\n"
        "            _out['model_id'] = str(_prof.get('upstream_model_id') or '')\n"
        "    print('__COLAB_PERF_METRICS__:' + json.dumps(_out, ensure_ascii=False))\n"
        "try:\n"
        "    _colab_auto_perf_collect()\n"
        "finally:\n"
        "    del _colab_auto_perf_collect\n"
    )


def _default_perf_metrics_result(session_name: str) -> dict[str, Any]:
    return {
        "ok": False,
        "session_name": session_name,
        "collected_at": _now_bjt().strftime("%H:%M:%S"),
        "kernel_state": "UNKNOWN",
        "channel": "error",
        "busy_skipped": False,
        "error": "",
        "service": "",
        "service_online": False,
        "engine_state": "offline",
        "strata_tag": "",
        "public_url": "",
        "openai_url": "",
        "model_id": "",
        "profile": {
            "preset_id": "",
            "override_mode": "",
            "a100_profile": "",
            "drafting": "",
            "kv": "",
            "kv_full_hbm": False,
            "prefill_chunk": 0,
            "ple_io": "",
            "reasoning_effort": "",
            "temperature": None,
        },
        "inference": {
            "recent_decode_tok_s": 0.0,
            "recent_ttft_ms": 0.0,
            "total_reqs": 0,
            "total_prompt_tokens": 0,
            "total_output_tokens": 0,
            "total_tokens": 0,
            "drafts_offered": 0,
            "drafts_accepted": 0,
            "draft_rate_pct": 0.0,
            "conv_cache_mib": 0,
        },
        "gpu": {
            "name": "N/A",
            "util_pct": 0.0,
            "mem_used_gb": 0.0,
            "mem_total_gb": 0.0,
            "mem_pct": 0.0,
            "temp_c": 0.0,
            "power_draw_w": 0.0,
            "power_limit_w": 0.0,
        },
        "host": {
            "cpu_pct": 0.0,
            "ram_used_gb": 0.0,
            "ram_total_gb": 0.0,
            "ram_pct": 0.0,
        },
    }


def _parse_perf_metrics_output(text: str) -> dict[str, Any] | None:
    if not isinstance(text, str) or "__COLAB_PERF_METRICS__:" not in text:
        return None
    for line in reversed(text.splitlines()):
        if "__COLAB_PERF_METRICS__:" not in line:
            continue
        raw_json = line.split("__COLAB_PERF_METRICS__:", 1)[1].strip()
        if not raw_json:
            continue
        try:
            parsed = json.loads(raw_json)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _merge_perf_payload(result: dict[str, Any], payload: Mapping[str, Any]) -> None:
    for key in ("service", "engine_state", "strata_tag", "public_url", "openai_url", "model_id"):
        if key in payload and payload[key] is not None:
            result[key] = str(payload[key])
    if "service_online" in payload:
        result["service_online"] = bool(payload["service_online"])
    pub = str(result.get("public_url") or "").strip()
    if pub and not str(result.get("openai_url") or "").strip():
        pub_no_slash = pub.rstrip("/")
        result["openai_url"] = pub if pub_no_slash.endswith("/v1") else f"{pub_no_slash}/v1"

    for sec in ("profile", "inference", "gpu", "host"):
        src_sec = payload.get(sec)
        if isinstance(src_sec, Mapping):
            dst_sec = result[sec]
            for k in list(dst_sec.keys()):
                if k in src_sec:
                    dst_sec[k] = src_sec[k]


def collect_session_performance_metrics(
    colab_bin: str | None,
    session_name: str,
    env: Mapping[str, str],
    global_opts: Any = None,
    *,
    timeout: float = 12.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: Any = None,
    proxy_probe_fn: Callable[..., tuple[bool, str, str]] | None = None,
) -> dict[str, Any]:
    """Collect live Strata/vLLM & GPU/Host telemetry via SSH (preferred, works while BUSY) or `colab exec`."""
    import colab_auto_ops as ops
    import colab_gpu_grabber as grabber
    import colab_ssh_helper as ssh_helper

    target = session_name.strip() if isinstance(session_name, str) else ""
    result = _default_perf_metrics_result(target)
    if not target or target == "?":
        result["error"] = "会话名无效，无法采集实时性能指标"
        return result
    if stop_event is not None and stop_event.is_set():
        result["kernel_state"] = "CANCELLED"
        result["error"] = "性能采集已取消"
        return result

    eff_timeout = max(1.0, float(timeout))
    has_bin = bool(colab_bin and isinstance(colab_bin, str) and colab_bin.strip())
    bin_str = colab_bin.strip() if has_bin and isinstance(colab_bin, str) else ""
    can_use_proxy = (proxy_probe_fn is not None) or (
        runner is subprocess.run and has_bin and ops._should_use_ssh_wrapper(bin_str)
    )
    prereq = ssh_helper.check_ssh_prerequisites() if runner is subprocess.run else None
    try_ssh = has_bin and (True if prereq is None else prereq.ready)
    ssh_in_cooldown = try_ssh and ops._is_ssh_telemetry_in_cooldown(target)

    pre_proxy_res: tuple[bool, str, str] | None = None
    if ssh_in_cooldown and can_use_proxy:
        pre_proxy_res = ops._probe_session_via_proxy(
            target,
            global_opts,
            timeout=min(eff_timeout, 10.0),
            ping_sessions=False,
            retries=1,
            stop_event=stop_event,
            proxy_probe_fn=proxy_probe_fn,
        )
        if pre_proxy_res is not None:
            p_ok, p_state, p_msg = pre_proxy_res
            if p_state in ("NOT_FOUND", "AUTH_ERROR"):
                result["kernel_state"] = p_state
                result["channel"] = "proxy"
                result["error"] = p_msg
                return result
            if p_ok and p_state == "BUSY":
                result["ok"] = True
                result["kernel_state"] = "BUSY"
                result["channel"] = "proxy_busy"
                result["busy_skipped"] = True
                return result

    probe_code = _build_remote_perf_metrics_code()

    # Channel 1: SSH (safe even when kernel is BUSY)
    if try_ssh and not ssh_in_cooldown:
        ssh_sub_args = ["ssh", "-s", target, "--", "python3", "-"]
        if runner is subprocess.run and ops._should_use_ssh_wrapper(bin_str):
            ssh_cmd = ssh_helper.build_ssh_wrapper_cmd(bin_str, ssh_sub_args, global_opts)
        else:
            ssh_cmd = grabber.build_colab_cmd(bin_str, ssh_sub_args, global_opts)

        ssh_proc = None
        ssh_timeout_exc: subprocess.TimeoutExpired | None = None
        ssh_os_exc: OSError | None = None
        if not ops._acquire_ssh_lock(stop_event):
            if stop_event is not None and stop_event.is_set():
                result["kernel_state"] = "CANCELLED"
                result["error"] = "性能采集已取消"
                return result
        else:
            try:
                ssh_proc = ops._exec_ops_command(
                    ssh_cmd,
                    env=env,
                    timeout=eff_timeout,
                    runner=runner,
                    input_text=probe_code,
                    stop_event=stop_event,
                )
            except subprocess.TimeoutExpired as exc:
                ssh_timeout_exc = exc
            except OSError as exc:
                ssh_os_exc = exc
            finally:
                ops._SSH_OPS_LOCK.release()

        if stop_event is not None and stop_event.is_set():
            result["kernel_state"] = "CANCELLED"
            result["error"] = "性能采集已取消"
            return result

        if ssh_timeout_exc is not None or ssh_os_exc is not None:
            ops._record_ssh_telemetry_failure(target)
        elif ssh_proc is not None:
            ssh_rc = ssh_proc.returncode
            ssh_stdout = ops._tail_text(ssh_proc.stdout)
            ssh_stderr = ops._tail_text(ssh_proc.stderr)
            ssh_proc = None
            ssh_combined = f"{ssh_stdout}\n{ssh_stderr}"
            ssh_lower = ssh_combined.lower()

            parsed = _parse_perf_metrics_output(ssh_stdout)
            if parsed is None and ssh_stderr:
                parsed = _parse_perf_metrics_output(ssh_stderr)

            if ssh_rc == 0 and parsed is not None:
                ops._record_ssh_telemetry_success(target)
                _merge_perf_payload(result, parsed)
                result["ok"] = True
                result["channel"] = "ssh"
                k_state = "ONLINE"
                if can_use_proxy and not (stop_event is not None and stop_event.is_set()):
                    p_res = ops._probe_session_via_proxy(
                        target,
                        global_opts,
                        timeout=min(eff_timeout, 5.0),
                        ping_sessions=False,
                        retries=0,
                        stop_event=stop_event,
                        proxy_probe_fn=proxy_probe_fn,
                    )
                    if p_res is not None and p_res[0] and p_res[1]:
                        k_state = p_res[1]
                result["kernel_state"] = k_state
                return result

            if "no active sessions" in ssh_lower or re.search(
                r"session\s+['\"]?[^'\"\n]+['\"]?\s+not\s+found", ssh_lower
            ):
                result["kernel_state"] = "NOT_FOUND"
                result["channel"] = "ssh"
                result["error"] = grabber._summarize_output(ssh_stdout, ssh_stderr)
                return result

            if (
                grabber.has_auth_error(ssh_combined)
                and "403" not in ssh_lower
                and "/colab/ssh" not in ssh_lower
            ):
                result["kernel_state"] = "AUTH_ERROR"
                result["channel"] = "ssh"
                result["error"] = grabber._summarize_output(ssh_stdout, ssh_stderr)
                return result

            if ops._is_ssh_fallback_error(ssh_rc, ssh_combined) or ssh_rc != 0:
                ops._record_ssh_telemetry_failure(target)

    if stop_event is not None and stop_event.is_set():
        result["kernel_state"] = "CANCELLED"
        result["error"] = "性能采集已取消"
        return result

    # Channel 2: Proxy check + `colab exec` when kernel is not BUSY
    if can_use_proxy:
        proxy_res = (
            pre_proxy_res
            if pre_proxy_res is not None
            else ops._probe_session_via_proxy(
                target,
                global_opts,
                timeout=min(eff_timeout, 10.0),
                ping_sessions=False,
                retries=1,
                stop_event=stop_event,
                proxy_probe_fn=proxy_probe_fn,
            )
        )
        if proxy_res is not None:
            p_ok, p_state, p_msg = proxy_res
            if p_state in ("NOT_FOUND", "AUTH_ERROR"):
                result["kernel_state"] = p_state
                result["channel"] = "proxy"
                result["error"] = p_msg
                return result
            if p_ok and p_state == "BUSY":
                result["ok"] = True
                result["kernel_state"] = "BUSY"
                result["channel"] = "proxy_busy"
                result["busy_skipped"] = True
                return result

    if not has_bin:
        result["channel"] = "error"
        result["error"] = "未配置 colab 可执行文件"
        return result

    exec_cmd = grabber.build_colab_cmd(
        bin_str,
        ["exec", "-s", target, "--timeout", f"{eff_timeout:g}"],
        global_opts,
    )
    try:
        exec_proc = ops._exec_ops_command(
            exec_cmd,
            env=env,
            timeout=eff_timeout,
            runner=runner,
            input_text=probe_code,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired:
        if can_use_proxy and not (stop_event is not None and stop_event.is_set()):
            re_res = ops._probe_session_via_proxy(
                target,
                global_opts,
                timeout=min(eff_timeout, 10.0),
                ping_sessions=False,
                retries=0,
                stop_event=stop_event,
                proxy_probe_fn=proxy_probe_fn,
            )
            if re_res is not None:
                if re_res[0] and re_res[1] == "BUSY":
                    result["ok"] = True
                    result["kernel_state"] = "BUSY"
                    result["channel"] = "proxy_busy"
                    result["busy_skipped"] = True
                    return result
                if re_res[1] in ("NOT_FOUND", "AUTH_ERROR"):
                    result["kernel_state"] = re_res[1]
        result["channel"] = "exec"
        result["error"] = f"性能采集 (colab exec) 超时 ({eff_timeout:g}s)"
        return result
    except OSError as exc:
        result["channel"] = "exec"
        result["error"] = f"启动性能采集 (colab exec) 失败: {exc}"
        return result

    if stop_event is not None and stop_event.is_set():
        result["kernel_state"] = "CANCELLED"
        result["error"] = "性能采集已取消"
        return result

    exec_rc = exec_proc.returncode
    exec_stdout = ops._tail_text(exec_proc.stdout)
    exec_stderr = ops._tail_text(exec_proc.stderr)
    exec_proc = None
    exec_combined = f"{exec_stdout}\n{exec_stderr}"
    exec_lower = exec_combined.lower()
    exec_summary = grabber._summarize_output(exec_stdout, exec_stderr)

    parsed_exec = _parse_perf_metrics_output(exec_stdout)
    if parsed_exec is None and exec_stderr:
        parsed_exec = _parse_perf_metrics_output(exec_stderr)
    if exec_rc == 0 and parsed_exec is not None:
        _merge_perf_payload(result, parsed_exec)
        result["ok"] = True
        result["channel"] = "exec"
        result["kernel_state"] = "IDLE"
        return result

    if grabber.has_auth_error(exec_combined):
        result["kernel_state"] = "AUTH_ERROR"
        result["channel"] = "exec"
        result["error"] = f"Colab 认证失败或已过期: {exec_summary}"
        return result
    if (
        "appears to be lost" in exec_lower
        or "not found" in exec_lower
        or "no active sessions" in exec_lower
    ):
        result["kernel_state"] = "NOT_FOUND"
        result["channel"] = "exec"
        result["error"] = f"会话已丢失或不存在: {exec_summary}"
        return result

    if can_use_proxy and not (stop_event is not None and stop_event.is_set()):
        re_res = ops._probe_session_via_proxy(
            target,
            global_opts,
            timeout=min(eff_timeout, 10.0),
            ping_sessions=False,
            retries=0,
            stop_event=stop_event,
            proxy_probe_fn=proxy_probe_fn,
        )
        if re_res is not None:
            if re_res[0] and re_res[1] == "BUSY":
                result["ok"] = True
                result["kernel_state"] = "BUSY"
                result["channel"] = "proxy_busy"
                result["busy_skipped"] = True
                return result
            if re_res[1] in ("NOT_FOUND", "AUTH_ERROR"):
                result["kernel_state"] = re_res[1]

    result["channel"] = "exec"
    result["error"] = (
        f"性能采集 (colab exec) 退出码 {exec_rc}: {exec_summary}"
        if exec_rc != 0
        else f"未能解析性能采集输出: {exec_summary}"
    )
    return result


def inspect_ipynb_plan(nb_path: Path | str) -> list[NotebookCellPlan]:
    """Inspect a local `.ipynb` file and return its code-cell execution plan and `# @param` fields."""
    p = Path(nb_path)
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return []
    cells = data.get("cells") if isinstance(data, dict) else None
    if not isinstance(cells, list):
        return []

    plans: list[NotebookCellPlan] = []
    code_idx = 0
    for cell in cells:
        if not isinstance(cell, dict) or cell.get("cell_type") != "code":
            continue
        code_idx += 1
        src = _cell_source_text(cell)
        m_title = _CELL_TITLE_RE.search(src)
        title = m_title.group(1).strip() if m_title else f"代码单元 #{code_idx}"
        skipped = _should_skip_cell(cell)
        skip_reason = "skip-autorun" if skipped else ""
        params = tuple(_parse_cell_params(code_idx, title, src))
        plans.append(
            NotebookCellPlan(
                cell_index=code_idx,
                title=title,
                skipped=skipped,
                skip_reason=skip_reason,
                params=params,
                is_monitor_cell=_is_monitor_dashboard_cell(title, src),
            )
        )
    return plans


def save_ipynb_param_updates(
    nb_path: Path | str,
    updates: Mapping[tuple[int, str], Any],
) -> int:
    """Update `# @param` default values in-place in a local `.ipynb` file. Returns count of updated fields."""
    p = Path(nb_path)
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    cells = data.get("cells")
    if not isinstance(cells, list):
        raise ValueError("不是有效的 .ipynb 笔记本文件")

    changed = 0
    code_idx = 0
    for cell in cells:
        if not isinstance(cell, dict) or cell.get("cell_type") != "code":
            continue
        code_idx += 1
        raw_src = cell.get("source", "")
        is_list = isinstance(raw_src, list)
        lines = (
            [str(x) for x in raw_src]
            if is_list
            else str(raw_src).splitlines(keepends=True)
        )
        modified = False
        for i, line in enumerate(lines):
            if "# @param" not in line:
                continue
            code_part, param_part = line.split("# @param", 1)
            if "=" not in code_part:
                continue
            lhs, _rhs = code_part.split("=", 1)
            var_name = lhs.strip()
            key = (code_idx, var_name)
            if key not in updates:
                continue
            new_val = updates[key]
            spec = param_part.strip()
            if isinstance(new_val, bool):
                val_lit = "True" if new_val else "False"
            elif new_val is None and _is_raw_param_spec(spec):
                val_lit = "None"
            elif isinstance(new_val, (int, float)) and _is_raw_param_spec(spec):
                val_lit = repr(new_val)
            else:
                val_lit = json.dumps(str(new_val), ensure_ascii=False)
            eol = "\n" if line.endswith("\n") else ""
            indent = line[: len(line) - len(line.lstrip())]
            lines[i] = f"{indent}{var_name} = {val_lit} # @param {spec}{eol}"
            modified = True
            changed += 1
        if modified:
            cell["source"] = lines if is_list else "".join(lines)

    if changed > 0:
        _write_text_atomic(p, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return changed


def _format_param_for_log(field: NotebookParamField) -> str:
    if field.is_secret:
        val_show = "***(已配置)" if str(field.value or "").strip() else "(留空)"
    else:
        val_txt = str(field.value)
        val_show = val_txt if len(val_txt) <= 64 else val_txt[:61] + "..."

    if field.kind == "boolean":
        opts_hint = "开关: True / False"
    elif field.options:
        short_opts = [
            (str(o).split("|")[0].strip() if "|" in str(o) else str(o))
            for o in field.options
        ]
        if len(short_opts) > 6:
            opts_str = " / ".join(short_opts[:6]) + f" 等共{len(short_opts)}项"
        else:
            opts_str = " / ".join(short_opts)
        prefix = "可选/自定义" if field.kind == "combo" else "可选"
        opts_hint = f"{prefix}: {opts_str}"
    else:
        opts_hint = "手动输入"
    return f"  • {field.name} = {val_show}  [{opts_hint}]"


def _log_ipynb_plan(
    plans: list[NotebookCellPlan],
    *,
    clock: Callable[[], datetime],
    log_callback: Callable[[str, str], None] | None,
    selected_cells: Sequence[int] | None = None,
) -> None:
    if not plans:
        return
    import colab_gpu_grabber as grabber

    sel_set = {int(i) for i in selected_cells} if selected_cells is not None else None
    effective_run = [
        c for c in plans if (c.cell_index in sel_set if sel_set is not None else not c.skipped)
    ]
    effective_skip = [
        c for c in plans if (c.cell_index not in sel_set if sel_set is not None else c.skipped)
    ]
    grabber.log(
        f"[AutoRun] 笔记本执行计划（共 {len(plans)} 个代码单元：将执行 {len(effective_run)} 个，跳过 {len(effective_skip)} 个）:",
        clock=clock,
        log_callback=log_callback,
    )
    for c in plans:
        is_skipped = (c.cell_index not in sel_set) if sel_set is not None else c.skipped
        if c.is_monitor_cell and is_skipped:
            reason = "监控看板，由原生面板运行"
        elif sel_set is not None and is_skipped:
            reason = "未勾选"
        else:
            reason = c.skip_reason or "skip-autorun"
        if is_skipped:
            grabber.log(
                f"  ⏭ 跳过单元 {c.cell_index}: {c.title} ({reason})",
                clock=clock,
                log_callback=log_callback,
            )
        else:
            grabber.log(
                f"  ▶ 执行单元 {c.cell_index}: {c.title}",
                clock=clock,
                log_callback=log_callback,
            )
            if c.params:
                grabber.log(
                    f"[AutoRun] 单元 {c.cell_index} 当前生效参数与可选项（共 {len(c.params)} 项，可在调试窗口或「参数...」修改）:",
                    clock=clock,
                    log_callback=log_callback,
                )
                for pf in c.params:
                    grabber.log(
                        _format_param_for_log(pf),
                        clock=clock,
                        log_callback=log_callback,
                    )


def _should_skip_cell(cell: Mapping[str, Any]) -> bool:
    """Return True when a notebook cell has tag `skip-autorun` or `# colab-auto: skip`."""
    if not isinstance(cell, Mapping):
        return False
    metadata = cell.get("metadata")
    if isinstance(metadata, Mapping):
        tags = metadata.get("tags")
        if isinstance(tags, (list, tuple, set)):
            for tag in tags:
                if isinstance(tag, str) and tag.strip().lower() == "skip-autorun":
                    return True
        elif isinstance(tags, str) and tags.strip().lower() == "skip-autorun":
            return True

    return bool(_SKIP_CELL_MARKER_RE.search(_cell_source_text(cell)))


def _prepare_filtered_ipynb(
    src_path: Path,
    dest_path: Path,
    base_hint: str = "",
    *,
    selected_cells: Sequence[int] | None = None,
) -> tuple[str, int]:
    """Copy `src_path` to `dest_path`, filtering by `selected_cells` (1-based code index) or `skip-autorun`."""
    try:
        text = src_path.read_text(encoding="utf-8-sig")
        data = json.loads(text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        if src_path.resolve() != dest_path.resolve():
            shutil.copy2(src_path, dest_path)
        return base_hint, 0

    cells = data.get("cells") if isinstance(data, dict) else None
    if not isinstance(cells, list):
        if src_path.resolve() != dest_path.resolve():
            shutil.copy2(src_path, dest_path)
        return base_hint, 0

    sel_set = {int(i) for i in selected_cells} if selected_cells is not None else None
    code_cells = 0
    skipped_count = 0
    filtered_cells: list[Any] = []
    for cell in cells:
        if isinstance(cell, dict) and cell.get("cell_type") == "code":
            code_cells += 1
            should_skip = (
                (code_cells not in sel_set)
                if sel_set is not None
                else _should_skip_cell(cell)
            )
            if should_skip:
                skipped_count += 1
                continue
        filtered_cells.append(cell)

    if skipped_count > 0:
        filtered_nb = dict(data)
        filtered_nb["cells"] = filtered_cells
        dest_path.write_text(json.dumps(filtered_nb, ensure_ascii=False, indent=1), encoding="utf-8")
        hint = (
            f"{len(cells)} 个单元（已选运行 {code_cells - skipped_count}/{code_cells} 个代码单元）"
            if sel_set is not None
            else f"{len(cells)} 个单元（含 {code_cells} 个代码单元，已跳过 {skipped_count} 个标记单元）"
        )
        return hint, skipped_count

    if src_path.resolve() != dest_path.resolve():
        shutil.copy2(src_path, dest_path)
    hint = base_hint or f"{len(cells)} 个单元（含 {code_cells} 个代码单元）"
    return hint, 0


def _filter_monitor_cells_for_exec(
    plans: Sequence[NotebookCellPlan],
    selected_cells: Sequence[int] | None,
    *,
    clock: Callable[[], datetime],
    log_callback: Callable[[str, str], None] | None,
) -> tuple[list[int] | None, bool]:
    """Filter out `is_monitor_cell` entries so infinite-loop dashboards never block `colab exec`.

    Returns `(effective_selected_cells, skip_all_as_monitor)`.
    """
    import colab_gpu_grabber as grabber

    plan_by_idx = {p.cell_index: p for p in plans}
    monitor_warn_msg = (
        "[AutoRun] 监控看板单元包含持续循环，建议在笔记控制台「📊 实时性能监控面板」启动，"
        "已自动跳过以免阻塞内核"
    )
    if selected_cells is not None:
        raw_selected = [int(i) for i in selected_cells]
        has_monitor = any(
            (idx in plan_by_idx and plan_by_idx[idx].is_monitor_cell)
            for idx in raw_selected
        )
        filtered = [
            idx
            for idx in raw_selected
            if not (idx in plan_by_idx and plan_by_idx[idx].is_monitor_cell)
        ]
        if has_monitor:
            grabber.log(monitor_warn_msg, clock=clock, level="WARN", log_callback=log_callback)
        if not filtered:
            return [], True
        return filtered, False

    unskipped_monitors = [p.cell_index for p in plans if p.is_monitor_cell and not p.skipped]
    if not unskipped_monitors:
        return None, False

    grabber.log(monitor_warn_msg, clock=clock, level="WARN", log_callback=log_callback)
    filtered_default = [
        p.cell_index for p in plans if not p.skipped and not p.is_monitor_cell
    ]
    if not filtered_default:
        return [], True
    return filtered_default, False


def _build_remote_notebook_exec_code(
    remote_path: str,
    *,
    continue_on_error: bool = False,
    selected_cells: Sequence[int] | None = None,
) -> str:
    """Generate Python stdin code to execute a remote `.ipynb` or `.py` inside Colab VM."""
    path_lit = json.dumps(remote_path)
    continue_lit = "True" if continue_on_error else "False"
    selected_lit = (
        f"set({sorted({int(x) for x in selected_cells})!r})"
        if selected_cells is not None
        else "None"
    )
    return (
        "def _colab_auto_run_nb():\n"
        "    import ast, json, os, re, runpy, sys, time\n"
        f"    _nb_path = {path_lit}\n"
        f"    _continue_on_error = {continue_lit}\n"
        f"    _selected_set = {selected_lit}\n"
        "    if (_nb_path.startswith('/content/drive/') or _nb_path.startswith('/drive/')) and not os.path.isfile(_nb_path):\n"
        "        for _ in range(5):\n"
        "            time.sleep(2)\n"
        "            if os.path.isfile(_nb_path):\n"
        "                break\n"
        "    if not os.path.isfile(_nb_path):\n"
        "        print(f'__COLAB_NB_ERROR__:not_found:{_nb_path}', file=sys.stderr)\n"
        "        sys.exit(1)\n"
        "    if _nb_path.lower().endswith('.py'):\n"
        "        try:\n"
        "            runpy.run_path(_nb_path, run_name='__main__')\n"
        "        except SystemExit as _exc:\n"
        "            if _exc.code not in (None, 0):\n"
        "                print(f'__COLAB_NB_ERROR__:py:{_exc}', file=sys.stderr)\n"
        "                sys.exit(1)\n"
        "        except Exception as _exc:\n"
        "            print(f'__COLAB_NB_ERROR__:py:{_exc}', file=sys.stderr)\n"
        "            sys.exit(1)\n"
        "        print('__COLAB_NB_OK__:py')\n"
        "        return\n"
        "    with open(_nb_path, 'r', encoding='utf-8-sig') as _fp:\n"
        "        _nb = json.load(_fp)\n"
        "    _cells = _nb.get('cells') or []\n"
        "    _skip_re = re.compile(r'#\\s*colab-auto\\s*:\\s*skip\\b', re.IGNORECASE)\n"
        "    _while_re = re.compile(r'\\bwhile\\s+True\\b')\n"
        "    def _is_monitor_src(_s):\n"
        "        _tree = None\n"
        "        try:\n"
        "            _tree = ast.parse(_s)\n"
        "        except SyntaxError:\n"
        "            _clean = []\n"
        "            for _ln in _s.splitlines():\n"
        "                _st = _ln.lstrip()\n"
        "                if _st.startswith(('!', '%')):\n"
        "                    _clean.append(_ln[:len(_ln) - len(_st)] + 'pass')\n"
        "                else:\n"
        "                    _clean.append(_ln)\n"
        "            try:\n"
        "                _tree = ast.parse('\\n'.join(_clean))\n"
        "            except SyntaxError:\n"
        "                _tree = None\n"
        "        if _tree is not None and hasattr(ast, 'unparse'):\n"
        "            for _nd in ast.walk(_tree):\n"
        "                if isinstance(_nd, ast.While) and isinstance(_nd.test, ast.Constant) and _nd.test.value is True:\n"
        "                    _us = ast.unparse(_nd)\n"
        "                    if 'display(HTML' in _us or 'clear_output' in _us:\n"
        "                        return True\n"
        "            return False\n"
        "        return bool(_while_re.search(_s)) and ('display(HTML' in _s or 'clear_output' in _s)\n"
        "    _code_idx = 0\n"
        "    _ran = 0\n"
        "    _total = 0\n"
        "    _skipped = 0\n"
        "    _errs = 0\n"
        "    _err_notes = []\n"
        "    for _cell in _cells:\n"
        "        if not isinstance(_cell, dict) or _cell.get('cell_type') != 'code':\n"
        "            continue\n"
        "        _code_idx += 1\n"
        "        _meta = _cell.get('metadata')\n"
        "        _tags = _meta.get('tags') if isinstance(_meta, dict) else None\n"
        "        _has_skip_tag = (\n"
        "            (isinstance(_tags, (list, tuple, set)) and any(isinstance(_t, str) and _t.strip().lower() == 'skip-autorun' for _t in _tags))\n"
        "            or (isinstance(_tags, str) and _tags.strip().lower() == 'skip-autorun')\n"
        "        )\n"
        "        _raw_src = _cell.get('source', '')\n"
        "        _src = ''.join(_raw_src) if isinstance(_raw_src, list) else str(_raw_src)\n"
        "        if _is_monitor_src(_src):\n"
        "            _skipped += 1\n"
        "            continue\n"
        "        if _selected_set is not None:\n"
        "            if _code_idx not in _selected_set:\n"
        "                _skipped += 1\n"
        "                continue\n"
        "        elif _has_skip_tag or _skip_re.search(_src):\n"
        "            _skipped += 1\n"
        "            continue\n"
        "        if not _src.strip():\n"
        "            continue\n"
        "        _total += 1\n"
        "        _res = get_ipython().run_cell(_src, store_history=False)\n"
        "        _err = getattr(_res, 'error_before_exec', None) or getattr(_res, 'error_in_exec', None)\n"
        "        if _err is not None or not getattr(_res, 'success', True):\n"
        "            _err_msg = str(_err) if _err is not None else 'execution failed'\n"
        "            if not _continue_on_error:\n"
        "                print(f'__COLAB_NB_ERROR__:cell_{_code_idx}:{_err_msg}', file=sys.stderr)\n"
        "                sys.exit(1)\n"
        "            _errs += 1\n"
        "            _err_notes.append(f'cell_{_code_idx}: {_err_msg}')\n"
        "            print(f'[colab-auto] cell_{_code_idx} failed (continue_on_error): {_err_msg}', file=sys.stderr)\n"
        "        else:\n"
        "            _ran += 1\n"
        "    if _continue_on_error:\n"
        "        if _total > 0 and _ran == 0:\n"
        "            _summary = '; '.join(_err_notes[:3])\n"
        "            print(f'__COLAB_NB_ERROR__:all_failed:{_errs}/{_total}:{_summary}', file=sys.stderr)\n"
        "            sys.exit(1)\n"
        "        print(f'__COLAB_NB_OK__:{_ran}/{_total}:skipped={_skipped}:errors={_errs}')\n"
        "    elif _skipped > 0:\n"
        "        print(f'__COLAB_NB_OK__:{_ran}:skipped={_skipped}')\n"
        "    else:\n"
        "        print(f'__COLAB_NB_OK__:{_ran}')\n"
        "try:\n"
        "    _colab_auto_run_nb()\n"
        "finally:\n"
        "    del _colab_auto_run_nb\n"
    )


def _count_local_ipynb_cells(path: Path) -> str:
    """Best-effort summary of total/code cells in a local `.ipynb` file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        cells = data.get("cells")
        if isinstance(cells, list):
            code_cells = sum(
                1 for c in cells if isinstance(c, dict) and c.get("cell_type") == "code"
            )
            return f"{len(cells)} 个单元（含 {code_cells} 个代码单元）"
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        pass
    return ""


def _inspect_colab_exec_output_notebook(
    nb_path: Path,
    *,
    continue_on_error: bool = False,
) -> tuple[bool, str] | None:
    """Inspect `<stem>_output.ipynb` emitted by `colab exec -f` for silent cell errors."""
    out_file = nb_path.with_name(f"{nb_path.stem}_output.ipynb")
    if not out_file.is_file():
        return None
    try:
        data = json.loads(out_file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("cells"), list):
        return None

    total_code_cells = 0
    ok_cells = 0
    error_cells = 0
    first_error: tuple[int, str, str] | None = None

    for cell in data["cells"]:
        if not isinstance(cell, dict) or cell.get("cell_type") != "code":
            continue
        if not _cell_source_text(cell).strip():
            continue
        total_code_cells += 1
        outputs = cell.get("outputs")
        err_out = None
        if isinstance(outputs, list):
            for out in outputs:
                if isinstance(out, dict) and out.get("output_type") == "error":
                    err_out = out
                    break
        if err_out is not None:
            error_cells += 1
            if first_error is None:
                ename = str(err_out.get("ename") or "Error").strip()
                evalue = str(err_out.get("evalue") or "").strip()
                first_error = (total_code_cells, ename, evalue)
        else:
            ok_cells += 1

    if total_code_cells == 0:
        return None

    if error_cells > 0:
        assert first_error is not None
        first_idx, ename, evalue = first_error
        err_preview_raw = (
            f"cell_{first_idx} {ename}: {evalue}" if evalue else f"cell_{first_idx} {ename}"
        )
        err_preview = " ".join(err_preview_raw.splitlines()).strip()
        if len(err_preview) > 160:
            err_preview = err_preview[:157].rstrip() + "..."
        if not continue_on_error or ok_cells == 0:
            return (
                False,
                f"笔记本执行中有 {error_cells}/{total_code_cells} 个代码单元报错（首个: {err_preview}）",
            )
        return (
            True,
            f"已执行 {ok_cells}/{total_code_cells} 个代码单元（容错跳过 {error_cells} 个报错单元，首个: {err_preview}）",
        )

    return True, f"全部 {total_code_cells} 个代码单元执行完成（无单元报错）"


def _extract_output_notebook_highlights(nb_path: Path) -> list[str]:
    """Extract key text highlights (e.g. public URLs / API summary) from `<stem>_output.ipynb`."""
    out_file = nb_path.with_name(f"{nb_path.stem}_output.ipynb")
    if not out_file.is_file():
        return []
    try:
        data = json.loads(out_file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return []
    cells = data.get("cells") if isinstance(data, dict) else None
    if not isinstance(cells, list):
        return []

    highlights: list[str] = []
    seen: set[str] = set()
    for cell in cells:
        if not isinstance(cell, dict) or cell.get("cell_type") != "code":
            continue
        for out in cell.get("outputs") or []:
            if not isinstance(out, dict):
                continue
            text = ""
            if out.get("output_type") == "stream":
                raw_t = out.get("text", "")
                text = "".join(raw_t) if isinstance(raw_t, list) else str(raw_t)
            elif isinstance(out.get("data"), dict):
                raw_t = out["data"].get("text/plain", "")
                text = "".join(raw_t) if isinstance(raw_t, list) else str(raw_t)
            for line in text.splitlines():
                s = _strip_ansi(line).strip()
                if not s:
                    continue
                if (
                    _PUBLIC_URL_RE.search(s)
                    or any(k in s for k in ("OpenAI", "Anthropic", "API Key", "Model ID", "就绪", "活动参数模板"))
                ) and s not in seen:
                    seen.add(s)
                    highlights.append(s)
                    if len(highlights) >= 12:
                        return highlights
    return highlights


def _finalize_ipynb_exec_result(
    nb_file: Path,
    res: NotebookRunResult,
    *,
    continue_on_error: bool,
    clock: Callable[[], datetime] = _now_bjt,
    log_callback: Callable[[str, str], None] | None = None,
) -> NotebookRunResult:
    """Apply `_inspect_colab_exec_output_notebook` verdict on top of a `colab exec -f` result."""
    import colab_gpu_grabber as grabber

    highlights = _extract_output_notebook_highlights(nb_file)
    if highlights and log_callback is not None:
        urls = []
        for h in highlights:
            for u in _PUBLIC_URL_RE.findall(h):
                if u not in urls:
                    urls.append(u)
        if urls:
            grabber.log(
                f"[AutoRun] 检测到外部公网 API 地址: {' | '.join(urls)}",
                clock=clock,
                level="SUCCESS",
                log_callback=log_callback,
            )

    if not res.ok:
        return res
    inspected = _inspect_colab_exec_output_notebook(
        nb_file, continue_on_error=continue_on_error
    )
    if inspected is None:
        return res
    inspected_ok, inspected_detail = inspected
    if not inspected_ok:
        return NotebookRunResult(
            ok=False,
            mode=res.mode,
            source=res.source,
            detail=inspected_detail,
            cells_hint=res.cells_hint,
        )
    merged_detail = (
        inspected_detail
        if (not res.detail or "报错单元" in inspected_detail)
        else f"{inspected_detail} | {res.detail}"[:300]
    )
    return NotebookRunResult(
        ok=True,
        mode=res.mode,
        source=res.source,
        detail=merged_detail,
        cells_hint=res.cells_hint,
    )


def _is_transient_exec_error(text: str) -> bool:
    """Return True if output indicates a transient connection/kernel startup failure."""
    lowered = text.lower()
    return any(pat in lowered for pat in _TRANSIENT_EXEC_PATTERNS)


def _precheck_kernel_before_exec(
    target: str,
    global_opts: Any = None,
    *,
    interrupt_if_busy: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stop_event: Any = None,
    clock: Callable[[], datetime] = _now_bjt,
    log_callback: Callable[[str, str], None] | None = None,
    proxy_probe_fn: Callable[..., tuple[bool, str, str]] | None = None,
    interrupt_fn: Callable[..., tuple[bool, str]] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    max_wait: float = 6.0,
    poll_interval: float | None = None,
) -> NotebookRunResult | None:
    """Fast proxy precheck before `colab exec`; rejects NOT_FOUND/AUTH_ERROR/BUSY (or interrupts BUSY)."""
    if runner is not subprocess.run and proxy_probe_fn is None:
        return None
    if stop_event is not None and stop_event.is_set():
        return NotebookRunResult(
            ok=False,
            mode="kernel",
            source="cancelled",
            detail="已收到停止信号，取消执行笔记本",
        )

    import colab_auto_ops as ops
    import colab_gpu_grabber as grabber

    def _probe_once(probe_timeout: float) -> tuple[bool, str, str] | None:
        probe_kwargs: dict[str, Any] = {
            "timeout": probe_timeout,
            "ping_sessions": False,
            "retries": 0,
            "stop_event": stop_event,
        }
        if proxy_probe_fn is not None:
            probe_kwargs["proxy_probe_fn"] = proxy_probe_fn
        try:
            return ops._probe_session_via_proxy(target, global_opts, **probe_kwargs)
        except Exception:
            return None

    probe_res = _probe_once(6.0)
    if probe_res is None:
        return None

    _p_ok, p_state, _p_msg = probe_res
    state_u = str(p_state or "").strip().upper()
    if state_u == "NOT_FOUND":
        msg = "远端会话已失效 (NOT_FOUND)，已取消执行以免无效等待。"
        grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
        return NotebookRunResult(ok=False, mode="kernel", source="session_lost", detail=msg)
    if state_u == "AUTH_ERROR":
        msg = "远端运行时代理认证失效 (AUTH_ERROR)，请重新 OAuth 登录或刷新会话后重试。"
        grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
        return NotebookRunResult(ok=False, mode="kernel", source="auth_error", detail=msg)
    if state_u != "BUSY":
        return None

    if not interrupt_if_busy:
        msg = (
            "远端内核当前正忙 (BUSY)，可能存在残留循环或正在运行的任务；"
            "已取消排队避免白等超时。请先点击「⏹ 停止当前执行」发送远端 SIGINT，"
            "或勾选「忙时自动中断」/ 点击「重启内核」后再试。"
        )
        grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
        return NotebookRunResult(ok=False, mode="kernel", source="kernel_busy", detail=msg)

    grabber.log(
        f"[AutoRun] 检测到远端内核正忙 (BUSY)，正在向会话 {target} 自动发送中断信号 (SIGINT)...",
        clock=clock,
        level="WARN",
        log_callback=log_callback,
    )
    int_callable = ops.interrupt_session_kernel if interrupt_fn is None else interrupt_fn
    try:
        if urlopen_fn is not None and interrupt_fn is None:
            ok_int, msg_int = int_callable(
                target, global_opts, timeout=8.0, urlopen_fn=urlopen_fn
            )
        else:
            ok_int, msg_int = int_callable(target, global_opts, timeout=8.0)
    except Exception as exc:
        ok_int, msg_int = False, str(exc)

    if not ok_int:
        msg = (
            f"远端内核当前正忙 (BUSY)，自动中断失败 ({msg_int})；"
            "建议使用「重启内核」后再试。"
        )
        grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
        return NotebookRunResult(ok=False, mode="kernel", source="kernel_busy", detail=msg)

    eff_interval = (
        float(poll_interval)
        if poll_interval is not None
        else (0.02 if (proxy_probe_fn is not None and runner is not subprocess.run) else 0.5)
    )
    eff_interval = max(0.005, eff_interval)
    deadline = time.monotonic() + max(0.0, float(max_wait))
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        step = min(eff_interval, remaining)
        if stop_event is not None:
            if stop_event.wait(step):
                return NotebookRunResult(
                    ok=False,
                    mode="kernel",
                    source="cancelled",
                    detail="已收到停止信号，取消等待内核中断",
                )
        else:
            time.sleep(step)
        re_res = _probe_once(4.0)
        if re_res is not None:
            r_ok, r_state, _r_msg = re_res
            r_up = str(r_state or "").strip().upper()
            if r_up == "NOT_FOUND":
                msg = "远端会话已失效 (NOT_FOUND)，已取消执行以免无效等待。"
                grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
                return NotebookRunResult(ok=False, mode="kernel", source="session_lost", detail=msg)
            if r_up == "AUTH_ERROR":
                msg = "远端运行时代理认证失效 (AUTH_ERROR)，请重新 OAuth 登录或刷新会话后重试。"
                grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
                return NotebookRunResult(ok=False, mode="kernel", source="auth_error", detail=msg)
            if r_ok and r_up in ("IDLE", "ONLINE"):
                grabber.log(
                    f"[AutoRun] 远端内核已中断并恢复空闲 ({r_up})，继续执行笔记本...",
                    clock=clock,
                    level="SUCCESS",
                    log_callback=log_callback,
                )
                return None

    msg = (
        "已自动发送远端中断信号 (SIGINT)，但等待 6s 后内核仍为 BUSY；"
        "可能存在阻塞调用或不可中断循环，建议使用「重启内核」后再试。"
    )
    grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
    return NotebookRunResult(ok=False, mode="kernel", source="kernel_busy", detail=msg)


def _exec_colab_subcommand(
    colab_bin: str,
    sub_args: list[str],
    env: Mapping[str, str],
    global_opts: Any,
    *,
    timeout: float,
    input_text: str | None,
    source: str,
    cells_hint: str,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    stop_event: Any = None,
    retry_delay: float | None = None,
    clock: Callable[[], datetime] = _now_bjt,
    log_callback: Callable[[str, str], None] | None = None,
    session_name: str = "",
    proxy_probe_fn: Callable[..., tuple[bool, str, str]] | None = None,
) -> NotebookRunResult:
    """Execute `colab exec ...` via `run_subprocess_managed` (real) or mock `runner`, with live streaming & idle timeout."""
    import colab_grab_guard as guard
    import colab_gpu_grabber as grabber

    cmd = grabber.build_colab_cmd(colab_bin, sub_args, global_opts)
    exec_timeout_val = max(0.0, float(timeout))
    # `colab exec --timeout` 是无输出空闲超时；这里对齐为 idle_timeout，避免下载大权重期间有活跃进度却被硬超时误杀
    idle_timeout_val: float | None = (
        None if exec_timeout_val <= 0.0 else max(60.0, exec_timeout_val + 30.0)
    )
    hard_cap_timeout: float | None = (
        None if exec_timeout_val <= 0.0 else max(3600.0, exec_timeout_val * 6.0)
    )
    proc_timeout: float | None = (
        None if exec_timeout_val <= 0.0 else max(30.0, exec_timeout_val + 30.0)
    )
    effective_retry_delay = (
        max(0.0, float(retry_delay))
        if retry_delay is not None
        else (2.0 if runner is subprocess.run else 0.0)
    )

    exec_env = dict(env)
    exec_env["PYTHONUNBUFFERED"] = "1"
    exec_env.setdefault("PYTHONIOENCODING", "utf-8")
    exec_env["NO_COLOR"] = "1"
    exec_env["RICH_FORCE_TERMINAL"] = "0"

    def _on_stream_line(stream_name: str, raw_line: str) -> None:
        if log_callback is None:
            return
        cleaned = _strip_ansi(raw_line).strip()
        if not cleaned:
            return
        if grabber.is_colab_update_banner_line(cleaned):
            return
        if cleaned.startswith("<IPython.core.display.HTML") or cleaned in ("<IPython.core.display.HTML object>",):
            return
        lvl = "INFO"
        low = cleaned.lower()
        if stream_name == "stderr" and any(k in low for k in ("error", "traceback", "exception", "failed", "fatal")):
            lvl = "ERROR"
        elif cleaned.startswith("❌") or "启动失败" in cleaned:
            lvl = "ERROR"
        elif cleaned.startswith("⚠️") or "warning" in low:
            lvl = "WARN"
        elif (
            _PUBLIC_URL_RE.search(cleaned)
            or any(k in cleaned for k in ("🎉", "✅", "连通自检", "OpenAI 外部 Base URL", "Anthropic / Claude URL"))
        ):
            lvl = "SUCCESS"
        grabber.log(
            f"[Kernel] {cleaned}",
            clock=clock,
            level=lvl,
            log_callback=log_callback,
        )

    for attempt in range(2):
        if stop_event is not None and stop_event.is_set():
            return NotebookRunResult(
                ok=False,
                mode="kernel",
                source=source,
                detail="已收到停止信号，取消执行笔记本",
                cells_hint=cells_hint,
            )

        try:
            if runner is subprocess.run:
                proc = guard.run_subprocess_managed(
                    cmd,
                    env=exec_env,
                    timeout=hard_cap_timeout,
                    idle_timeout=idle_timeout_val,
                    input_text=input_text,
                    creationflags=grabber._subprocess_creationflags(subprocess.run),
                    stop_event=stop_event,
                    on_line=_on_stream_line if log_callback is not None else None,
                )
            else:
                kwargs: dict[str, Any] = {
                    "env": exec_env,
                    "capture_output": True,
                    "text": True,
                    "encoding": "utf-8",
                    "errors": "replace",
                    "timeout": proc_timeout,
                }
                if input_text is not None:
                    kwargs["input"] = input_text
                else:
                    kwargs["stdin"] = subprocess.DEVNULL
                proc = runner(cmd, **kwargs)
        except subprocess.TimeoutExpired as exc:
            raw_out = (
                exc.output.decode("utf-8", errors="replace")
                if isinstance(exc.output, (bytes, bytearray))
                else (exc.output or "")
            )
            raw_err = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, (bytes, bytearray))
                else (exc.stderr or "")
            )
            tail_raw = f"{raw_out}\n{raw_err}"
            cleaned_tail = grabber.strip_colab_update_banner(_strip_ansi(tail_raw))
            tail_lines = [ln.strip() for ln in cleaned_tail.splitlines() if ln.strip()]
            tail_hint = f" | 最后输出: {' // '.join(tail_lines[-3:])[:220]}" if tail_lines else ""
            target_sess = session_name.strip() if isinstance(session_name, str) else ""
            if not target_sess:
                for idx, tok in enumerate(sub_args):
                    if tok in ("-s", "--session") and idx + 1 < len(sub_args):
                        target_sess = str(sub_args[idx + 1] or "").strip()
                        break
            busy_suffix = ""
            if (
                (runner is subprocess.run or proxy_probe_fn is not None)
                and target_sess
                and target_sess != "?"
                and not (stop_event is not None and stop_event.is_set())
            ):
                try:
                    import colab_auto_ops as ops

                    re_kwargs: dict[str, Any] = {
                        "timeout": 4.0,
                        "ping_sessions": False,
                        "retries": 0,
                        "stop_event": stop_event,
                    }
                    if proxy_probe_fn is not None:
                        re_kwargs["proxy_probe_fn"] = proxy_probe_fn
                    re_res = ops._probe_session_via_proxy(target_sess, global_opts, **re_kwargs)
                    if re_res is not None and re_res[0] and str(re_res[1] or "").upper() == "BUSY":
                        busy_suffix = (
                            "（复核远端内核仍为 BUSY，可能存在未结束循环或长耗时任务，"
                            "可点「⏹ 停止当前执行」发 SIGINT 或「重启内核」）"
                        )
                except Exception:
                    pass
            return NotebookRunResult(
                ok=False,
                mode="kernel",
                source=source,
                detail=f"自动执行笔记本超时 (无新输出超过 {exec_timeout_val:g}s){tail_hint}{busy_suffix}",
                cells_hint=cells_hint,
            )
        except OSError as exc:
            return NotebookRunResult(
                ok=False,
                mode="kernel",
                source=source,
                detail=f"启动 colab exec 失败: {exc}",
                cells_hint=cells_hint,
            )

        stdout = (proc.stdout or "")[-16384:]
        stderr = (proc.stderr or "")[-16384:]
        combined = f"{stdout}\n{stderr}"
        summary = grabber._summarize_output(stdout, stderr)

        if "__COLAB_NB_ERROR__:" in combined:
            err_line = next(
                (ln.strip() for ln in combined.splitlines() if "__COLAB_NB_ERROR__:" in ln),
                summary,
            )
            return NotebookRunResult(
                ok=False,
                mode="kernel",
                source=source,
                detail=f"远端笔记本执行单元报错: {err_line}",
                cells_hint=cells_hint,
            )

        if proc.returncode == 0:
            ok_match = _NB_OK_SUMMARY_RE.search(combined)
            if ok_match:
                ran_cnt = int(ok_match.group(1))
                total_cnt = int(ok_match.group(2))
                err_cnt = int(ok_match.group(4))
                if total_cnt > 0 and ran_cnt == 0:
                    return NotebookRunResult(
                        ok=False,
                        mode="kernel",
                        source=source,
                        detail=f"远端笔记本全部单元执行失败: {summary}",
                        cells_hint=cells_hint,
                    )
                if err_cnt > 0:
                    err_lines = [
                        ln.strip()
                        for ln in stderr.splitlines()
                        if "failed (continue_on_error)" in ln
                    ]
                    if err_lines and err_lines[0] not in summary:
                        summary = f"{summary} | {err_lines[0]}"[:300]
            return NotebookRunResult(
                ok=True,
                mode="kernel",
                source=source,
                detail=summary,
                cells_hint=cells_hint,
            )

        if stop_event is not None and stop_event.is_set():
            return NotebookRunResult(
                ok=False,
                mode="kernel",
                source=source,
                detail="已收到停止信号，取消执行笔记本",
                cells_hint=cells_hint,
            )

        if attempt == 0 and _is_transient_exec_error(combined):
            if effective_retry_delay > 0.0:
                if stop_event is not None:
                    if stop_event.wait(effective_retry_delay):
                        return NotebookRunResult(
                            ok=False,
                            mode="kernel",
                            source=source,
                            detail="已收到停止信号，取消重试执行笔记本",
                            cells_hint=cells_hint,
                        )
                else:
                    time.sleep(effective_retry_delay)
            continue

        return NotebookRunResult(
            ok=False,
            mode="kernel",
            source=source,
            detail=f"colab exec 退出码 {proc.returncode}: {summary}",
            cells_hint=cells_hint,
        )

    return NotebookRunResult(
        ok=False,
        mode="kernel",
        source=source,
        detail="colab exec 执行失败",
        cells_hint=cells_hint,
    )


def _download_and_exec_remote_ipynb(
    *,
    colab_bin: str,
    target: str,
    env: Mapping[str, str],
    global_opts: Any,
    download_url: str,
    temp_filename: str,
    fallback_filename: str,
    source: str,
    source_label: str,
    timeout_val: float,
    timeout_arg: str,
    continue_on_error: bool = False,
    selected_cells: Sequence[int] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    urlopen_fn: Callable[..., Any],
    clock: Callable[[], datetime],
    log_callback: Callable[[str, str], None] | None,
    stop_event: Any,
    fail_msg_builder: Callable[[str], str],
    interrupt_if_busy: bool = False,
    proxy_probe_fn: Callable[..., tuple[bool, str, str]] | None = None,
) -> NotebookRunResult:
    """Download a remote `.ipynb` into an isolated temp dir, filter skipped cells, and exec it."""
    import colab_gpu_grabber as grabber

    dl_timeout = min(30.0, max(5.0, timeout_val or 30.0))
    with tempfile.TemporaryDirectory(prefix="colab_nb_") as tmpdir:
        name_part = _normalize_temp_ipynb_name(temp_filename, fallback=fallback_filename)
        dest_file = Path(tmpdir) / name_part
        dl_ok, dl_detail = _download_notebook_to_temp(
            download_url,
            dest_file,
            timeout=dl_timeout,
            urlopen_fn=urlopen_fn,
        )
        if not dl_ok:
            msg = fail_msg_builder(dl_detail)
            grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
            return NotebookRunResult(ok=False, mode="kernel", source=source, detail=msg)
        plans = inspect_ipynb_plan(dest_file)
        effective_selected, monitor_only = _filter_monitor_cells_for_exec(
            plans,
            selected_cells,
            clock=clock,
            log_callback=log_callback,
        )
        if monitor_only:
            msg = "监控看板单元由控制台原生性能面板实时呈现，已安全跳过死循环执行"
            grabber.log(f"[AutoRun] {msg}", clock=clock, level="INFO", log_callback=log_callback)
            return NotebookRunResult(
                ok=True,
                mode="kernel",
                source=source,
                detail=msg,
                cells_hint=dl_detail,
            )
        precheck_res = _precheck_kernel_before_exec(
            target,
            global_opts,
            interrupt_if_busy=interrupt_if_busy,
            runner=runner,
            stop_event=stop_event,
            clock=clock,
            log_callback=log_callback,
            proxy_probe_fn=proxy_probe_fn,
        )
        if precheck_res is not None:
            return precheck_res
        _log_ipynb_plan(
            plans,
            clock=clock,
            log_callback=log_callback,
            selected_cells=effective_selected,
        )
        cells_hint, _skipped = _prepare_filtered_ipynb(
            dest_file,
            dest_file,
            base_hint=dl_detail,
            selected_cells=effective_selected,
        )
        res = _exec_colab_subcommand(
            colab_bin,
            ["exec", "-s", target, "-f", str(dest_file), "--timeout", timeout_arg],
            env,
            global_opts,
            timeout=timeout_val,
            input_text=None,
            source=source,
            cells_hint=cells_hint,
            runner=runner,
            stop_event=stop_event,
            clock=clock,
            log_callback=log_callback,
            session_name=target,
            proxy_probe_fn=proxy_probe_fn,
        )
        res = _finalize_ipynb_exec_result(
            dest_file, res, continue_on_error=continue_on_error, clock=clock, log_callback=log_callback
        )
    grabber.log(
        f"[AutoRun] {source_label}笔记本执行{'成功' if res.ok else '失败'}: {res.detail}",
        clock=clock,
        level="INFO" if res.ok else "WARN",
        log_callback=log_callback,
    )
    return res


def run_notebook_on_session(
    colab_bin: str,
    session_name: str,
    env: Mapping[str, str],
    global_opts: Any = None,
    *,
    notebook_path: str = "",
    notebook_url: str | None = None,
    timeout: float = 300.0,
    continue_on_error: bool = False,
    selected_cells: Sequence[int] | None = None,
    clock: Callable[[], datetime] = _now_bjt,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
    log_callback: Callable[[str, str], None] | None = None,
    stop_event: Any = None,
    interrupt_if_busy: bool = False,
    proxy_probe_fn: Callable[..., tuple[bool, str, str]] | None = None,
) -> NotebookRunResult:
    """Resolve and run a notebook (VM path, local `.ipynb`/`.py`, GitHub, Gist, or Drive) on `session_name`."""
    import colab_gpu_grabber as grabber

    target = session_name.strip() if isinstance(session_name, str) else ""
    if not target or target == "?":
        msg = (
            "会话名无效或为孤儿会话 [?]，无法通过 colab exec 自动执行；"
            "请先刷新会话、使用具名会话，或切换「浏览器油猴脚本」自动运行模式。"
        )
        grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
        return NotebookRunResult(ok=False, mode="kernel", source="session", detail=msg)

    timeout_val = max(0.0, float(timeout))
    timeout_arg = f"{timeout_val:g}"
    path_raw = _strip_path_quotes(notebook_path)
    path_is_url = path_raw.lower().startswith(("http://", "https://"))

    # 1. Remote VM path (/content/... or /drive/...)
    if path_raw.startswith(("/content/", "/drive/")):
        precheck_res = _precheck_kernel_before_exec(
            target,
            global_opts,
            interrupt_if_busy=interrupt_if_busy,
            runner=runner,
            stop_event=stop_event,
            clock=clock,
            log_callback=log_callback,
            proxy_probe_fn=proxy_probe_fn,
        )
        if precheck_res is not None:
            return precheck_res
        grabber.log(
            f"[AutoRun] 正在通过内核执行远端 VM 笔记本/脚本 {path_raw} ({target})...",
            clock=clock,
            log_callback=log_callback,
        )
        stdin_code = _build_remote_notebook_exec_code(
            path_raw,
            continue_on_error=continue_on_error,
            selected_cells=selected_cells,
        )
        res = _exec_colab_subcommand(
            colab_bin,
            ["exec", "-s", target, "--timeout", timeout_arg],
            env,
            global_opts,
            timeout=timeout_val,
            input_text=stdin_code,
            source="remote_vm",
            cells_hint=path_raw,
            runner=runner,
            stop_event=stop_event,
            clock=clock,
            log_callback=log_callback,
            session_name=target,
            proxy_probe_fn=proxy_probe_fn,
        )
        grabber.log(
            f"[AutoRun] 远端执行{'成功' if res.ok else '失败'}: {res.detail}",
            clock=clock,
            level="INFO" if res.ok else "WARN",
            log_callback=log_callback,
        )
        return res

    # 2 & 3. Local file path (.ipynb copied/filtered to temp dir; .py executed directly)
    if path_raw and not path_is_url:
        local_path = Path(path_raw)
        if not local_path.is_file():
            msg = f"指定的本地笔记本或脚本不存在: {local_path}"
            grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
            return NotebookRunResult(ok=False, mode="kernel", source="local_file", detail=msg)

        if local_path.suffix.lower() == ".ipynb":
            grabber.log(
                f"[AutoRun] 正在隔离临时副本并执行本地笔记本 {local_path} ({target})...",
                clock=clock,
                log_callback=log_callback,
            )
            plans = inspect_ipynb_plan(local_path)
            effective_selected, monitor_only = _filter_monitor_cells_for_exec(
                plans,
                selected_cells,
                clock=clock,
                log_callback=log_callback,
            )
            if monitor_only:
                msg = "监控看板单元由控制台原生性能面板实时呈现，已安全跳过死循环执行"
                grabber.log(f"[AutoRun] {msg}", clock=clock, level="INFO", log_callback=log_callback)
                return NotebookRunResult(
                    ok=True,
                    mode="kernel",
                    source="local_ipynb",
                    detail=msg,
                    cells_hint=_count_local_ipynb_cells(local_path),
                )
            precheck_res = _precheck_kernel_before_exec(
                target,
                global_opts,
                interrupt_if_busy=interrupt_if_busy,
                runner=runner,
                stop_event=stop_event,
                clock=clock,
                log_callback=log_callback,
                proxy_probe_fn=proxy_probe_fn,
            )
            if precheck_res is not None:
                return precheck_res
            _log_ipynb_plan(
                plans,
                clock=clock,
                log_callback=log_callback,
                selected_cells=effective_selected,
            )
            with tempfile.TemporaryDirectory(prefix="colab_nb_") as tmpdir:
                tmp_nb = Path(tmpdir) / _normalize_temp_ipynb_name(local_path.name)
                base_hint = _count_local_ipynb_cells(local_path)
                cells_hint, _skipped = _prepare_filtered_ipynb(
                    local_path, tmp_nb, base_hint=base_hint, selected_cells=effective_selected
                )
                res = _exec_colab_subcommand(
                    colab_bin,
                    ["exec", "-s", target, "-f", str(tmp_nb), "--timeout", timeout_arg],
                    env,
                    global_opts,
                    timeout=timeout_val,
                    input_text=None,
                    source="local_ipynb",
                    cells_hint=cells_hint,
                    runner=runner,
                    stop_event=stop_event,
                    clock=clock,
                    log_callback=log_callback,
                    session_name=target,
                    proxy_probe_fn=proxy_probe_fn,
                )
                res = _finalize_ipynb_exec_result(
                    tmp_nb, res, continue_on_error=continue_on_error, clock=clock, log_callback=log_callback
                )
            grabber.log(
                f"[AutoRun] 本地 .ipynb 执行{'成功' if res.ok else '失败'}: {res.detail}",
                clock=clock,
                level="INFO" if res.ok else "WARN",
                log_callback=log_callback,
            )
            return res

        precheck_res = _precheck_kernel_before_exec(
            target,
            global_opts,
            interrupt_if_busy=interrupt_if_busy,
            runner=runner,
            stop_event=stop_event,
            clock=clock,
            log_callback=log_callback,
            proxy_probe_fn=proxy_probe_fn,
        )
        if precheck_res is not None:
            return precheck_res
        grabber.log(
            f"[AutoRun] 正在执行本地脚本 {local_path} ({target})...",
            clock=clock,
            log_callback=log_callback,
        )
        res = _exec_colab_subcommand(
            colab_bin,
            ["exec", "-s", target, "-f", str(local_path), "--timeout", timeout_arg],
            env,
            global_opts,
            timeout=timeout_val,
            input_text=None,
            source="local_py",
            cells_hint=local_path.name,
            runner=runner,
            stop_event=stop_event,
            clock=clock,
            log_callback=log_callback,
            session_name=target,
            proxy_probe_fn=proxy_probe_fn,
        )
        grabber.log(
            f"[AutoRun] 本地脚本执行{'成功' if res.ok else '失败'}: {res.detail}",
            clock=clock,
            level="INFO" if res.ok else "WARN",
            log_callback=log_callback,
        )
        return res

    # 4. Empty notebook_path or HTTP/HTTPS URL -> resolve (GitHub raw / Gist / Google Drive / fallback)
    url_raw = path_raw if path_is_url else (notebook_url.strip() if isinstance(notebook_url, str) else "")
    if not url_raw:
        msg = (
            "未指定可自动执行的笔记本路径或链接：请选择本地 .ipynb/.py 文件、"
            "填写 VM 路径（/content/... 或 /drive/...）、使用公开 GitHub/Gist 链接，"
            "或切换为「浏览器油猴脚本」自动运行模式。"
        )
        grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
        return NotebookRunResult(ok=False, mode="kernel", source="none", detail=msg)

    raw_github_url = _resolve_github_raw_url(url_raw)
    if raw_github_url:
        grabber.log(
            f"[AutoRun] 正在拉取 GitHub 笔记本 {raw_github_url}...",
            clock=clock,
            log_callback=log_callback,
        )
        raw_name = Path(urlsplit(raw_github_url).path).name or "notebook.ipynb"
        return _download_and_exec_remote_ipynb(
            colab_bin=colab_bin,
            target=target,
            env=env,
            global_opts=global_opts,
            download_url=raw_github_url,
            temp_filename=raw_name,
            fallback_filename="notebook.ipynb",
            source="github",
            source_label="GitHub ",
            timeout_val=timeout_val,
            timeout_arg=timeout_arg,
            continue_on_error=continue_on_error,
            selected_cells=selected_cells,
            runner=runner,
            urlopen_fn=urlopen_fn,
            clock=clock,
            log_callback=log_callback,
            stop_event=stop_event,
            fail_msg_builder=lambda dl_detail: f"下载 GitHub 笔记本失败 ({raw_github_url}): {dl_detail}",
            interrupt_if_busy=interrupt_if_busy,
            proxy_probe_fn=proxy_probe_fn,
        )

    raw_gist_url = _resolve_gist_raw_url(url_raw)
    if raw_gist_url:
        grabber.log(
            f"[AutoRun] 正在拉取 Gist 笔记本 {raw_gist_url}...",
            clock=clock,
            log_callback=log_callback,
        )
        gist_segs = [s for s in urlsplit(raw_gist_url).path.split("/") if s]
        gist_stem = gist_segs[1] if len(gist_segs) >= 2 else "gist_notebook"
        return _download_and_exec_remote_ipynb(
            colab_bin=colab_bin,
            target=target,
            env=env,
            global_opts=global_opts,
            download_url=raw_gist_url,
            temp_filename=f"{gist_stem}.ipynb",
            fallback_filename="gist_notebook.ipynb",
            source="gist",
            source_label="Gist ",
            timeout_val=timeout_val,
            timeout_arg=timeout_arg,
            continue_on_error=continue_on_error,
            selected_cells=selected_cells,
            runner=runner,
            urlopen_fn=urlopen_fn,
            clock=clock,
            log_callback=log_callback,
            stop_event=stop_event,
            fail_msg_builder=lambda dl_detail: f"下载 Gist 笔记本失败 ({raw_gist_url}): {dl_detail}",
            interrupt_if_busy=interrupt_if_busy,
            proxy_probe_fn=proxy_probe_fn,
        )

    drive_id = _extract_drive_file_id(url_raw)
    if drive_id:
        direct_url = f"https://drive.google.com/uc?export=download&id={quote(drive_id, safe='')}"
        grabber.log(
            f"[AutoRun] 正在尝试获取 Google Drive 笔记本 ({drive_id})...",
            clock=clock,
            log_callback=log_callback,
        )
        return _download_and_exec_remote_ipynb(
            colab_bin=colab_bin,
            target=target,
            env=env,
            global_opts=global_opts,
            download_url=direct_url,
            temp_filename=f"{drive_id}.ipynb",
            fallback_filename="drive_notebook.ipynb",
            source="drive",
            source_label="Google Drive ",
            timeout_val=timeout_val,
            timeout_arg=timeout_arg,
            continue_on_error=continue_on_error,
            selected_cells=selected_cells,
            runner=runner,
            urlopen_fn=urlopen_fn,
            clock=clock,
            log_callback=log_callback,
            stop_event=stop_event,
            fail_msg_builder=lambda dl_detail: (
                "无法直接下载私有 Google Drive 笔记本（受 google-colab-cli 的 drive.file 权限策略限制，"
                "直链返回登录页或 403/404）。可行办法：1) 选择本地 .ipynb 副本路径；"
                "2) 开启挂载 Drive 并填写远端 VM 路径（如 /content/drive/MyDrive/xxx.ipynb）；"
                "3) 切换为「浏览器油猴脚本」自动运行模式并安装 .user.js。"
                f"（详情: {dl_detail}）"
            ),
            interrupt_if_busy=interrupt_if_busy,
            proxy_probe_fn=proxy_probe_fn,
        )

    msg = (
        f"当前笔记本链接暂不支持从内核自动拉取执行 ({url_raw})；"
        "请填写本地 .ipynb/.py 文件路径、VM 内路径（/content/... 或 /drive/...）、"
        "GitHub/Gist Colab 链接，或切换为「浏览器油猴脚本」模式。"
    )
    grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
    return NotebookRunResult(ok=False, mode="kernel", source="unsupported_url", detail=msg)
