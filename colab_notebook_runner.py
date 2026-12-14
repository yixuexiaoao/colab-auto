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
_PUBLIC_URL_RE = re.compile(
    r"https://[a-zA-Z0-9-]+(?:\.trycloudflare\.com|\.ngrok-free\.app|\.ngrok\.io|\.gradio\.live)(?:/v1)?"
)
_SESSION_STATE_FILENAME = "session_notebook_states.json"
_SESSION_STATE_LOCK = threading.Lock()
_MAX_PERSISTED_LOG_LINES = 250
_SECRET_PARAM_RE = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD)", re.IGNORECASE)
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
                is_raw = "raw" in tail_txt
                kind = "combo" if "allow-input" in tail_txt else "dropdown"
        elif "boolean" in spec:
            kind = "boolean"
        elif "raw" in spec or "number" in spec or "integer" in spec or "slider" in spec:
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
            return "raw" in clean[end_pos + 1 :]
    if "boolean" in clean:
        return False
    return any(tok in clean for tok in ("raw", "number", "integer", "slider"))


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
                    h_lines = [_strip_ansi(ln).rstrip() for ln in raw_h.splitlines() if ln.strip()][-60:]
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
        reason = "未勾选" if (sel_set is not None and is_skipped) else (c.skip_reason or "skip-autorun")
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


def _build_remote_notebook_exec_code(
    remote_path: str,
    *,
    continue_on_error: bool = False,
) -> str:
    """Generate Python stdin code to execute a remote `.ipynb` or `.py` inside Colab VM."""
    path_lit = json.dumps(remote_path)
    continue_lit = "True" if continue_on_error else "False"
    return (
        "def _colab_auto_run_nb():\n"
        "    import json, os, re, runpy, sys, time\n"
        f"    _nb_path = {path_lit}\n"
        f"    _continue_on_error = {continue_lit}\n"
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
        "    _ran = 0\n"
        "    _total = 0\n"
        "    _skipped = 0\n"
        "    _errs = 0\n"
        "    _err_notes = []\n"
        "    for _idx, _cell in enumerate(_cells, start=1):\n"
        "        if not isinstance(_cell, dict) or _cell.get('cell_type') != 'code':\n"
        "            continue\n"
        "        _meta = _cell.get('metadata')\n"
        "        _tags = _meta.get('tags') if isinstance(_meta, dict) else None\n"
        "        _has_skip_tag = (\n"
        "            (isinstance(_tags, (list, tuple, set)) and any(isinstance(_t, str) and _t.strip().lower() == 'skip-autorun' for _t in _tags))\n"
        "            or (isinstance(_tags, str) and _tags.strip().lower() == 'skip-autorun')\n"
        "        )\n"
        "        _raw_src = _cell.get('source', '')\n"
        "        _src = ''.join(_raw_src) if isinstance(_raw_src, list) else str(_raw_src)\n"
        "        if _has_skip_tag or _skip_re.search(_src):\n"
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
        "                print(f'__COLAB_NB_ERROR__:cell_{_idx}:{_err_msg}', file=sys.stderr)\n"
        "                sys.exit(1)\n"
        "            _errs += 1\n"
        "            _err_notes.append(f'cell_{_idx}: {_err_msg}')\n"
        "            print(f'[colab-auto] cell_{_idx} failed (continue_on_error): {_err_msg}', file=sys.stderr)\n"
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
            tail_raw = f"{exc.output or ''}\n{exc.stderr or ''}"
            tail_lines = [_strip_ansi(ln).strip() for ln in tail_raw.splitlines() if _strip_ansi(ln).strip()]
            tail_hint = f" | 最后输出: {' // '.join(tail_lines[-3:])[:220]}" if tail_lines else ""
            return NotebookRunResult(
                ok=False,
                mode="kernel",
                source=source,
                detail=f"自动执行笔记本超时 (无新输出超过 {exec_timeout_val:g}s){tail_hint}",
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
    runner: Callable[..., subprocess.CompletedProcess[str]],
    urlopen_fn: Callable[..., Any],
    clock: Callable[[], datetime],
    log_callback: Callable[[str, str], None] | None,
    stop_event: Any,
    fail_msg_builder: Callable[[str], str],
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
        _log_ipynb_plan(inspect_ipynb_plan(dest_file), clock=clock, log_callback=log_callback)
        cells_hint, _skipped = _prepare_filtered_ipynb(
            dest_file, dest_file, base_hint=dl_detail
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
        grabber.log(
            f"[AutoRun] 正在通过内核执行远端 VM 笔记本/脚本 {path_raw} ({target})...",
            clock=clock,
            log_callback=log_callback,
        )
        stdin_code = _build_remote_notebook_exec_code(
            path_raw,
            continue_on_error=continue_on_error,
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
            _log_ipynb_plan(
                inspect_ipynb_plan(local_path),
                clock=clock,
                log_callback=log_callback,
                selected_cells=selected_cells,
            )
            with tempfile.TemporaryDirectory(prefix="colab_nb_") as tmpdir:
                tmp_nb = Path(tmpdir) / _normalize_temp_ipynb_name(local_path.name)
                base_hint = _count_local_ipynb_cells(local_path)
                cells_hint, _skipped = _prepare_filtered_ipynb(
                    local_path, tmp_nb, base_hint=base_hint, selected_cells=selected_cells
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
            runner=runner,
            urlopen_fn=urlopen_fn,
            clock=clock,
            log_callback=log_callback,
            stop_event=stop_event,
            fail_msg_builder=lambda dl_detail: f"下载 GitHub 笔记本失败 ({raw_github_url}): {dl_detail}",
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
            runner=runner,
            urlopen_fn=urlopen_fn,
            clock=clock,
            log_callback=log_callback,
            stop_event=stop_event,
            fail_msg_builder=lambda dl_detail: f"下载 Gist 笔记本失败 ({raw_gist_url}): {dl_detail}",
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
        )

    msg = (
        f"当前笔记本链接暂不支持从内核自动拉取执行 ({url_raw})；"
        "请填写本地 .ipynb/.py 文件路径、VM 内路径（/content/... 或 /drive/...）、"
        "GitHub/Gist Colab 链接，或切换为「浏览器油猴脚本」模式。"
    )
    grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
    return NotebookRunResult(ok=False, mode="kernel", source="unsupported_url", detail=msg)
