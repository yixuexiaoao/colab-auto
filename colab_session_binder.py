#!/usr/bin/env python3
"""Native Colab notebook-hash (nbh) binding and Jupyter session pre-registration.

Fixes browser attach failures where CLI-created runtimes (which upstream
`google-colab-cli` allocates with a random UUID4 `nbh` and empty `/api/sessions`)
show "未知笔记本 / 代码执行程序已断开连接" in Colab Web.

All top-level imports belong to the Python standard library so helper functions
and unit tests work without external dependencies; `colab_cli` and `requests`
are imported lazily inside runtime operations.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit
import uuid

DEFAULT_COLAB_HOST = "https://colab.research.google.com"
DEFAULT_EMPTY_NOTEBOOK_URL = f"{DEFAULT_COLAB_HOST}/notebooks/empty.ipynb"
DEFAULT_EMPTY_NOTEBOOK_FILE_ID = "/v2/external/notebooks/empty.ipynb"
DEFAULT_BINDINGS_PATH = Path(__file__).resolve().parent / "session_bindings.json"
BINDER_JSON_MARKER = "__COLAB_BINDER_JSON__:"

_BJT = timezone(timedelta(hours=8))
_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")
_DRIVE_FILE_D_RE = re.compile(r"^/file/d/([^/]+)")
_COLAB_HOSTS = frozenset({"colab.research.google.com", "colab.sandbox.google.com"})
_RETRYABLE_HTTP_STATUS = frozenset({429, 502, 503, 504})


@dataclass(frozen=True)
class NotebookTarget:
    """Resolved Colab notebook target and derived protocol identifiers."""

    file_id: str | None
    source: str
    canonical_url: str
    title: str
    nbh: str | None
    session_path: str | None


@dataclass(frozen=True)
class SessionBinding:
    """Persisted mapping between an assigned runtime endpoint and a Colab notebook."""

    endpoint: str
    session_name: str
    hardware: str
    canonical_url: str
    notebook_url: str
    file_id: str
    nbh: str
    session_path: str
    kernel_id: str | None = None
    jupyter_session_id: str | None = None
    bound_at: str = ""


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


def _validate_authuser(authuser: str) -> str:
    clean = authuser.strip() if isinstance(authuser, str) else ""
    if clean and not _ASCII_DIGITS_RE.fullmatch(clean):
        raise ValueError(
            f"Invalid --authuser {authuser!r}; must be a non-negative integer"
        )
    return clean


def compute_colab_notebook_hash(file_id: str) -> str:
    """Compute the 44-char web-safe base64 `nbh` matching Colab's frontend `LPc`.

    Matches `external_binary.js`:
      KPc(a) -> [["fileId"], [fileId]]
      LPc(a) -> web-safe base64 of SHA-256(JSON.stringify(KPc(a))) with `.` padding.
    """
    if not isinstance(file_id, str) or not file_id:
        raise ValueError("file_id must be a non-empty string")
    payload = json.dumps([["fileId"], [file_id]], separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").replace("=", ".")


def build_colab_session_path(file_id: str) -> str:
    """Build `/api/sessions` path matching Colab frontend `dOc`."""
    if not isinstance(file_id, str) or not file_id:
        raise ValueError("file_id must be a non-empty string")
    return f"fileId={quote(file_id, safe='')}"


def extract_file_id_from_session_path(session_path: str) -> str | None:
    """Extract `fileId` from a Jupyter session `path` formatted by Colab (`dOc`)."""
    if not isinstance(session_path, str) or not session_path:
        return None
    for key, val in parse_qsl(session_path, keep_blank_values=True):
        if key == "fileId" and val:
            return val
    return None


def _gist_file_hash(filename: str) -> str:
    """Match Colab's `iO` / `vEb` gist anchor hash helper."""
    if not filename:
        return ""
    stem = re.sub(r"\.ipynb$", "", filename.lower(), flags=re.IGNORECASE)
    normalized = re.sub(r"[^a-z0-9_]+", "-", stem).rstrip("-")
    return f"file-{normalized}-ipynb"


def _clean_query_and_fragment(
    query: str,
    fragment: str,
    *,
    authuser: str = "",
    drop_params: set[str] | None = None,
) -> tuple[str, str]:
    drop_keys = {"dbu", "colab_auto_run"}
    if drop_params:
        drop_keys |= drop_params

    kept_params = [
        (k, v)
        for k, v in parse_qsl(query, keep_blank_values=True)
        if k not in drop_keys and not (authuser and k == "authuser")
    ]
    if authuser:
        kept_params.append(("authuser", authuser))
    clean_query = urlencode(kept_params)

    clean_fragment = ""
    if fragment:
        kept_frag_parts: list[str] = []
        for item in fragment.split("&"):
            if not item:
                continue
            key = item.split("=", 1)[0]
            if key in ("datalabBackendUrl", "colab_auto_run"):
                continue
            kept_frag_parts.append(item)
        clean_fragment = "&".join(kept_frag_parts)

    return clean_query, clean_fragment


def _extract_param_from_fragment_or_query(
    query: str, fragment: str, key: str
) -> str | None:
    for q_k, q_v in parse_qsl(query, keep_blank_values=True):
        if q_k == key and q_v:
            return unquote(q_v)
    if fragment:
        for item in fragment.split("&"):
            if "=" in item:
                f_k, f_v = item.split("=", 1)
                if f_k == key and f_v:
                    return unquote(f_v.replace("%2F", "/"))
    return None


def _infer_source_from_file_id(file_id: str) -> tuple[str, str]:
    if file_id.startswith("/v2/external/notebooks/"):
        title = file_id.rsplit("/", 1)[-1] or "empty.ipynb"
        return "bundled", title
    if file_id.startswith("https://github.com/"):
        title = file_id.rsplit("/", 1)[-1] or "GitHub Notebook"
        return "github", title
    if file_id.startswith("https://gist.github.com/"):
        title = file_id.rsplit("/", 1)[-1] or "Gist Notebook"
        return "gist", title
    return "drive", "Colab Notebook"


def parse_colab_notebook_target(
    notebook_url: str | None,
    *,
    authuser: str = "",
    host: str = DEFAULT_COLAB_HOST,
) -> NotebookTarget:
    """Resolve a Colab/Drive URL into its `fileId`, `nbh`, `session_path`, and clean URL."""
    clean_authuser = _validate_authuser(authuser)
    host_clean = host.rstrip("/")
    host_netloc = urlsplit(host_clean).netloc.lower()
    known_colab_hosts = set(_COLAB_HOSTS)
    if host_netloc:
        known_colab_hosts.add(host_netloc)

    raw = notebook_url.strip() if isinstance(notebook_url, str) else ""
    if not raw:
        query_str = urlencode([("authuser", clean_authuser)]) if clean_authuser else ""
        parts_default = urlsplit(f"{host_clean}/notebooks/empty.ipynb")
        canonical = urlunsplit(
            (parts_default.scheme, parts_default.netloc, parts_default.path, query_str, "")
        )
        file_id = DEFAULT_EMPTY_NOTEBOOK_FILE_ID
        return NotebookTarget(
            file_id=file_id,
            source="bundled",
            canonical_url=canonical,
            title="empty.ipynb",
            nbh=compute_colab_notebook_hash(file_id),
            session_path=build_colab_session_path(file_id),
        )

    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(
            f"Invalid --notebook-url {notebook_url!r}; must start with http:// or https://"
        )

    netloc_lower = parts.netloc.lower()
    path_clean = parts.path or "/"

    # 1. Google Drive sharing links -> rewrite cleanly to Colab /drive/<ID>
    if netloc_lower == "drive.google.com":
        drive_id: str | None = None
        match = _DRIVE_FILE_D_RE.match(path_clean)
        if match:
            drive_id = match.group(1)
        elif path_clean.rstrip("/") == "/open":
            for q_k, q_v in parse_qsl(parts.query, keep_blank_values=True):
                if q_k == "id" and q_v:
                    drive_id = q_v
                    break
        if drive_id:
            host_parts = urlsplit(host_clean)
            clean_q, clean_f = _clean_query_and_fragment(
                parts.query,
                parts.fragment,
                authuser=clean_authuser,
                drop_params={"id", "usp"},
            )
            canonical = urlunsplit(
                (host_parts.scheme, host_parts.netloc, f"/drive/{drive_id}", clean_q, clean_f)
            )
            return NotebookTarget(
                file_id=drive_id,
                source="drive",
                canonical_url=canonical,
                title="Colab Notebook",
                nbh=compute_colab_notebook_hash(drive_id),
                session_path=build_colab_session_path(drive_id),
            )

    # 2. External non-Colab URL
    if netloc_lower not in known_colab_hosts:
        return NotebookTarget(
            file_id=None,
            source="external",
            canonical_url=raw,
            title=raw,
            nbh=None,
            session_path=None,
        )

    # 3. Colab host URLs
    clean_q, clean_f = _clean_query_and_fragment(
        parts.query,
        parts.fragment,
        authuser=clean_authuser,
    )
    canonical = urlunsplit((parts.scheme, parts.netloc, path_clean, clean_q, clean_f))

    segments = [seg for seg in path_clean.split("/") if seg]
    file_id: str | None = None
    source = "unknown"
    title = "Colab Notebook"

    if len(segments) >= 2 and segments[0] == "drive":
        file_id = unquote(segments[1])
        source = "drive"
        title = "Colab Notebook"
    elif len(segments) >= 2 and segments[0] == "notebooks":
        subpath = "/".join(segments[1:])
        file_id = f"/v2/external/notebooks/{subpath}"
        source = "bundled"
        title = segments[-1] or "empty.ipynb"
    elif (
        len(segments) >= 5
        and segments[0] == "github"
        and segments[3] == "blob"
    ):
        org = segments[1]
        repo = segments[2]
        branch = unquote(segments[4])
        rest = "/".join(unquote(s) for s in segments[5:])
        if org and repo and branch and rest:
            file_id = f"https://github.com/{org}/{repo}/blob/{branch}/{rest}"
            source = "github"
            title = rest.rsplit("/", 1)[-1] or "GitHub Notebook"
    elif len(segments) >= 3 and segments[0] == "gist":
        user = unquote(segments[1])
        gist_id = unquote(segments[2])
        filename = unquote(segments[3]) if len(segments) >= 4 else ""
        file_hash = _gist_file_hash(filename) if filename else ""
        if not file_hash:
            for item in parts.fragment.split("&"):
                if item.startswith("file-"):
                    file_hash = item
                    break
        if user and gist_id:
            file_id = f"https://gist.github.com/{user}/{gist_id}" + (
                f"#{file_hash}" if file_hash else ""
            )
            source = "gist"
            title = filename or f"{gist_id}.ipynb"
    elif not segments:
        frag_fid = _extract_param_from_fragment_or_query(
            parts.query, parts.fragment, "fileId"
        )
        if frag_fid:
            file_id = frag_fid
            source, title = _infer_source_from_file_id(frag_fid)
            if source == "drive":
                clean_q2, clean_f2 = _clean_query_and_fragment(
                    parts.query,
                    parts.fragment,
                    authuser=clean_authuser,
                    drop_params={"fileId"},
                )
                # Also strip fileId from fragment if moving to /drive/<id>
                if clean_f2:
                    frag_kept = [
                        it
                        for it in clean_f2.split("&")
                        if it.split("=", 1)[0] != "fileId"
                    ]
                    clean_f2 = "&".join(frag_kept)
                canonical = urlunsplit(
                    (parts.scheme, parts.netloc, f"/drive/{file_id}", clean_q2, clean_f2)
                )

    if file_id:
        return NotebookTarget(
            file_id=file_id,
            source=source,
            canonical_url=canonical,
            title=title,
            nbh=compute_colab_notebook_hash(file_id),
            session_path=build_colab_session_path(file_id),
        )

    return NotebookTarget(
        file_id=None,
        source=source,
        canonical_url=canonical,
        title=title,
        nbh=None,
        session_path=None,
    )


def build_bound_notebook_url(
    notebook_url: str | None,
    *,
    authuser: str = "",
    host: str = DEFAULT_COLAB_HOST,
) -> str:
    """Return the clean canonical browser URL for opening a bound Colab notebook."""
    return parse_colab_notebook_target(
        notebook_url, authuser=authuser, host=host
    ).canonical_url


# ---------------------------------------------------------------------------
# Local binding store (`session_bindings.json`)
# ---------------------------------------------------------------------------


def _binding_from_mapping(endpoint: str, raw: Mapping[str, Any]) -> SessionBinding | None:
    file_id = str(raw.get("file_id", "")).strip()
    nbh = str(raw.get("nbh", "")).strip()
    canonical_url = str(raw.get("canonical_url", "")).strip()
    session_path = str(raw.get("session_path", "")).strip()
    if not (endpoint and file_id and nbh and canonical_url):
        return None
    if not session_path:
        session_path = build_colab_session_path(file_id)
    kernel_id_raw = raw.get("kernel_id")
    jsess_raw = raw.get("jupyter_session_id")
    return SessionBinding(
        endpoint=endpoint,
        session_name=str(raw.get("session_name", "")).strip(),
        hardware=str(raw.get("hardware", "")).strip().upper(),
        canonical_url=canonical_url,
        notebook_url=str(raw.get("notebook_url", canonical_url)).strip(),
        file_id=file_id,
        nbh=nbh,
        session_path=session_path,
        kernel_id=str(kernel_id_raw) if kernel_id_raw else None,
        jupyter_session_id=str(jsess_raw) if jsess_raw else None,
        bound_at=str(raw.get("bound_at", "")),
    )


def load_session_bindings(path: Path | None = None) -> dict[str, SessionBinding]:
    """Load persisted endpoint -> `SessionBinding` map from JSON."""
    target = Path(path) if path is not None else DEFAULT_BINDINGS_PATH
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(parsed, Mapping):
        return {}

    raw_map = parsed.get("bindings", parsed) if "bindings" in parsed else parsed
    if not isinstance(raw_map, Mapping):
        return {}

    result: dict[str, SessionBinding] = {}
    for ep, item in raw_map.items():
        if not isinstance(ep, str) or not isinstance(item, Mapping):
            continue
        binding = _binding_from_mapping(ep.strip(), item)
        if binding is not None:
            result[binding.endpoint] = binding
    return result


def _write_bindings_atomic(target: Path, bindings: Mapping[str, SessionBinding]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "bindings": {ep: asdict(b) for ep, b in bindings.items()},
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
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
            handle.write(text)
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


def save_session_binding(
    binding: SessionBinding,
    *,
    path: Path | None = None,
    active_endpoints: set[str] | None = None,
    max_entries: int = 100,
) -> None:
    """Persist `binding` atomically, pruning inactive endpoints and capping total entries."""
    target = Path(path) if path is not None else DEFAULT_BINDINGS_PATH
    bindings = load_session_bindings(target)
    if active_endpoints is not None:
        keep = set(active_endpoints) | {binding.endpoint}
        bindings = {ep: b for ep, b in bindings.items() if ep in keep}
    bindings[binding.endpoint] = binding
    if max_entries is not None:
        limit = max(1, int(max_entries))
        if len(bindings) > limit:
            others = [
                (idx, ep, b)
                for idx, (ep, b) in enumerate(bindings.items())
                if ep != binding.endpoint
            ]
            others.sort(
                key=lambda item: (item[2].bound_at or "", item[0]),
                reverse=True,
            )
            keep_eps = {ep for _, ep, _ in others[: limit - 1]}
            keep_eps.add(binding.endpoint)
            bindings = {ep: b for ep, b in bindings.items() if ep in keep_eps}
    _write_bindings_atomic(target, bindings)


def get_session_binding(
    endpoint: str,
    *,
    path: Path | None = None,
) -> SessionBinding | None:
    """Return the persisted `SessionBinding` for `endpoint`, if present."""
    clean = endpoint.strip() if isinstance(endpoint, str) else ""
    if not clean:
        return None
    return load_session_bindings(path).get(clean)


def prune_session_bindings(
    active_endpoints: set[str],
    *,
    path: Path | None = None,
) -> None:
    """Remove bindings whose endpoints are no longer active on the server."""
    target = Path(path) if path is not None else DEFAULT_BINDINGS_PATH
    if not target.exists():
        return
    bindings = load_session_bindings(target)
    pruned = {ep: b for ep, b in bindings.items() if ep in active_endpoints}
    if len(pruned) != len(bindings):
        _write_bindings_atomic(target, pruned)


# ---------------------------------------------------------------------------
# Jupyter `/api/sessions` registration against runtime proxy
# ---------------------------------------------------------------------------


def _redact_token(text: str, token: str) -> str:
    if not text:
        return text
    if token and token in text:
        return text.replace(token, "<REDACTED>")
    return text


def _close_response_safely(resp: Any) -> None:
    if resp is None:
        return
    close_fn = getattr(resp, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def _pick_default_kernel_name(
    session_obj: Any,
    base_url: str,
    headers: Mapping[str, str],
    timeout: float,
) -> str:
    resp: Any = None
    try:
        resp = session_obj.get(
            f"{base_url}/api/kernelspecs",
            headers=dict(headers),
            timeout=min(timeout, 10.0),
        )
        if getattr(resp, "status_code", 0) == 200:
            data = resp.json()
            if isinstance(data, Mapping):
                default_name = data.get("default")
                if isinstance(default_name, str) and default_name.strip():
                    return default_name.strip()
                specs = data.get("kernelspecs")
                if isinstance(specs, Mapping) and specs:
                    if "python3" in specs:
                        return "python3"
                    first_key = next(iter(specs.keys()))
                    if isinstance(first_key, str) and first_key.strip():
                        return first_key.strip()
    except Exception:
        pass
    finally:
        _close_response_safely(resp)
    return "python3"


def register_jupyter_session(
    proxy_url: str,
    proxy_token: str,
    *,
    file_id: str,
    title: str = "Colab Notebook",
    http_session: Any = None,
    timeout: float = 15.0,
    retries: int = 3,
    retry_backoff: float = 1.5,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str | None, str | None, str]:
    """Ensure a Jupyter session for `file_id` exists on the assigned Colab runtime."""
    base_url = proxy_url.rstrip("/")
    if not base_url or not proxy_token:
        return False, None, None, "missing_runtime_proxy_info"

    import requests

    own_session = http_session is None
    sess = http_session if http_session is not None else requests.Session()
    headers = {
        "X-Colab-Runtime-Proxy-Token": proxy_token,
        "X-Colab-Client-Agent": "colab-cli",
        "Accept": "application/json",
    }
    session_path = build_colab_session_path(file_id)
    last_detail = "unknown_error"

    try:
        max_attempts = max(1, int(retries))
        for attempt in range(max_attempts):
            try:
                list_retry = False
                list_resp: Any = None
                try:
                    list_resp = sess.get(
                        f"{base_url}/api/sessions",
                        headers=headers,
                        timeout=timeout,
                    )
                    list_code = int(getattr(list_resp, "status_code", 0))
                    if list_code == 200:
                        existing = list_resp.json()
                        if isinstance(existing, list):
                            for item in existing:
                                if not isinstance(item, Mapping):
                                    continue
                                if (
                                    extract_file_id_from_session_path(
                                        str(item.get("path", ""))
                                    )
                                    == file_id
                                ):
                                    kernel_obj = item.get("kernel")
                                    kernel_id = (
                                        str(kernel_obj.get("id"))
                                        if isinstance(kernel_obj, Mapping)
                                        and kernel_obj.get("id")
                                        else None
                                    )
                                    jsess_id = (
                                        str(item.get("id")) if item.get("id") else None
                                    )
                                    return (
                                        True,
                                        kernel_id,
                                        jsess_id,
                                        "reused_existing_jupyter_session",
                                    )
                    elif list_code in _RETRYABLE_HTTP_STATUS:
                        last_detail = f"GET /api/sessions HTTP {list_code}"
                        list_retry = True
                finally:
                    _close_response_safely(list_resp)

                if list_retry:
                    if attempt + 1 < max_attempts:
                        sleep_fn(retry_backoff * (attempt + 1))
                        continue
                    return False, None, None, last_detail

                kernel_name = _pick_default_kernel_name(
                    sess, base_url, headers, timeout
                )
                create_payload = {
                    "name": quote(title or "Colab Notebook", safe=""),
                    "path": session_path,
                    "type": "notebook",
                    "kernel": {"name": kernel_name},
                }
                create_retry = False
                create_resp: Any = None
                try:
                    create_resp = sess.post(
                        f"{base_url}/api/sessions",
                        headers=headers,
                        json=create_payload,
                        timeout=timeout,
                    )
                    create_code = int(getattr(create_resp, "status_code", 0))
                    if create_code in (200, 201):
                        created = create_resp.json()
                        kernel_obj = (
                            created.get("kernel") if isinstance(created, Mapping) else None
                        )
                        kernel_id = (
                            str(kernel_obj.get("id"))
                            if isinstance(kernel_obj, Mapping) and kernel_obj.get("id")
                            else None
                        )
                        jsess_id = (
                            str(created.get("id"))
                            if isinstance(created, Mapping) and created.get("id")
                            else None
                        )
                        return (
                            True,
                            kernel_id,
                            jsess_id,
                            "created_jupyter_session",
                        )

                    body_preview = _redact_token(
                        str(getattr(create_resp, "text", ""))[:160].strip(),
                        proxy_token,
                    )
                    last_detail = f"POST /api/sessions HTTP {create_code}: {body_preview}"
                    if create_code in _RETRYABLE_HTTP_STATUS:
                        create_retry = True
                finally:
                    _close_response_safely(create_resp)

                if create_retry and attempt + 1 < max_attempts:
                    sleep_fn(retry_backoff * (attempt + 1))
                    continue
                return False, None, None, last_detail
            except Exception as exc:
                last_detail = _redact_token(str(exc), proxy_token)
                if attempt + 1 < max_attempts:
                    sleep_fn(retry_backoff * (attempt + 1))
                    continue
                return False, None, None, last_detail
    finally:
        if own_session:
            _close_response_safely(sess)

    return False, None, None, last_detail


# ---------------------------------------------------------------------------
# Bound runtime assignment & ensure-session workflow via colab_cli
# ---------------------------------------------------------------------------


def _init_colab_state(*, auth: str | None = None, config_path: str | None = None):
    from colab_cli.auth import AuthProvider
    from colab_cli.common import state

    prev_client = getattr(state, "_client", None)
    if prev_client is not None:
        _close_response_safely(getattr(prev_client, "session", None))
    if auth:
        state.auth_provider = AuthProvider(auth.lower())
    else:
        state.auth_provider = AuthProvider.OAUTH2
    state.config_path = config_path or None
    state._store = None
    state._client = None
    state._sessions = None
    return state


def _make_bound_client(base_client: Any) -> Any:
    """Wrap a `colab_cli.client.Client` so `assign()` accepts raw 44-char `nbh` strings."""
    import requests
    from colab_cli.client import (
        TUN_ENDPOINT,
        Client,
        ColabEnvironment,
        Shape,
    )

    class _BoundColabClient(Client):
        def _build_assign_url(
            self,
            notebook_hash,
            variant=None,
            accelerator=None,
            shape=None,
        ) -> str:
            if isinstance(notebook_hash, str):
                url = f"{self.colab_domain.rstrip('/')}{TUN_ENDPOINT}/assign"
                params = {"nbh": notebook_hash}
                if variant:
                    params["variant"] = variant.value
                if accelerator:
                    params["accelerator"] = accelerator.value
                if shape == Shape.HIGH_RAM:
                    params["shape"] = "hm"
                req = requests.Request("GET", url, params=params)
                return req.prepare().url
            return super()._build_assign_url(
                notebook_hash, variant=variant, accelerator=accelerator, shape=shape
            )

    env = ColabEnvironment(
        domain=base_client.colab_domain,
        api=base_client.colab_api_domain,
    )
    return _BoundColabClient(env, base_client.session, logger=getattr(base_client, "logger", None))


def _hardware_matches_target(actual_hw: str, target_hw: str) -> bool:
    actual_u = actual_hw.strip().upper()
    target_u = target_hw.strip().upper()
    if actual_u == target_u:
        return True
    if target_u == "CPU" and actual_u in ("CPU", "CPU-HIGH", "NONE"):
        return True
    return False


def _save_local_session_state(
    state_obj: Any,
    *,
    session_name: str,
    token: str,
    proxy_url: str,
    endpoint: str,
    token_expires_at: datetime | None,
    variant_val: str,
    accelerator_val: str,
    machine_shape_name: str,
    kernel_id: str | None,
) -> None:
    if state_obj is None or not hasattr(state_obj, "store"):
        return
    try:
        from colab_cli.state import SessionState
    except ImportError:
        SessionState = None

    if SessionState is not None:
        session_record = SessionState(
            name=session_name,
            token=token,
            url=proxy_url,
            endpoint=endpoint,
            token_expires_at=token_expires_at,
            variant=variant_val,
            accelerator=accelerator_val,
            machine_shape=machine_shape_name,
            kernel_id=kernel_id,
            session_id=None,
        )
        state_obj.store.add(session_record)
    if hasattr(state_obj, "history"):
        try:
            state_obj.history.log_event(
                session_name,
                "session_created",
                {
                    "endpoint": endpoint,
                    "variant": variant_val,
                    "accelerator": accelerator_val,
                    "machine_shape": machine_shape_name,
                    "bound_notebook": True,
                },
            )
        except Exception:
            pass


def _format_request_error_body(exc: Any) -> str:
    """Return a concise, XSSI-stripped, token-redacted preview of `ColabRequestError.response_body`."""
    raw = getattr(exc, "response_body", None)
    if not isinstance(raw, str) or not raw.strip():
        return ""
    cleaned = raw.lstrip()
    if cleaned.startswith(")]}'"):
        cleaned = cleaned[4:].lstrip()
    collapsed = " ".join(cleaned.splitlines()).strip()
    collapsed = re.sub(
        r"(Bearer\s+|token[\"']?\s*[:=]\s*[\"']?)([A-Za-z0-9._\-]{8,})",
        r"\1<REDACTED>",
        collapsed,
        flags=re.IGNORECASE,
    )
    if len(collapsed) > 220:
        collapsed = collapsed[:217].rstrip() + "..."
    return collapsed


def allocate_bound_session(
    *,
    gpu: str,
    session_name: str | None = None,
    high_mem: bool = False,
    notebook_url: str | None = None,
    authuser: str = "",
    auth: str | None = None,
    config_path: str | None = None,
    before_endpoints: set[str] | None = None,
    reuse_existing: bool = False,
    bindings_path: Path | None = None,
    state_obj: Any = None,
    client_override: Any = None,
    http_session: Any = None,
) -> dict[str, Any]:
    """Assign a Colab runtime bound to the target notebook's `nbh` and register `/api/sessions`."""
    target = parse_colab_notebook_target(notebook_url, authuser=authuser)
    if not target.file_id or not target.nbh or not target.session_path:
        return {
            "ok": False,
            "error": (
                f"Notebook URL ({target.canonical_url}) 无法解析为 Colab 支持的笔记本 fileId，"
                "无法绑定会话。"
            ),
        }

    from colab_cli.client import (
        Accelerator,
        ColabRequestError,
        HIGH_MEM_ONLY_ACCELERATORS,
        PostAssignmentResponse,
        Shape,
        TooManyAssignmentsError,
    )
    from colab_cli.commands.session import (
        GPU_ACCELERATORS,
        TPU_ACCELERATORS,
        resolve_runtime_options,
    )
    from colab_cli.utils import get_status_code

    target_hw = gpu.strip().upper()
    if target_hw == "CPU":
        gpu_arg, tpu_arg = None, None
    elif target_hw.lower() in TPU_ACCELERATORS:
        gpu_arg, tpu_arg = None, target_hw
    elif target_hw.lower() in GPU_ACCELERATORS:
        gpu_arg, tpu_arg = target_hw, None
    else:
        return {"ok": False, "error": f"不支持的目标型号: {gpu}"}

    variant, accelerator, shape = resolve_runtime_options(
        gpu_arg, tpu_arg, high_mem=high_mem
    )
    if high_mem and accelerator in HIGH_MEM_ONLY_ACCELERATORS and sys.stderr is not None:
        try:
            print(
                "[colab] --high-mem ignored: this accelerator only offers one machine shape.",
                file=sys.stderr,
                flush=True,
            )
        except OSError:
            pass

    own_state = state_obj is None and client_override is None
    if own_state:
        state_obj = _init_colab_state(auth=auth, config_path=config_path)

    try:
        base_client = client_override if client_override is not None else state_obj.client
        bound_client = _make_bound_client(base_client)

        name = session_name or uuid.uuid4().hex[:6]
        if sys.stdout is not None:
            try:
                print(f"[colab] Creating session '{name}'...", flush=True)
            except OSError:
                pass

        try:
            res = bound_client.assign(
                target.nbh,
                variant=variant,
                accelerator=accelerator,
                shape=shape,
            )
        except TooManyAssignmentsError as exc:
            return {
                "ok": False,
                "error": (
                    "Allocation refused (HTTP 412 precondition failed): too many active "
                    f"sessions or capacity limit reached ({exc})"
                ),
            }
        except ColabRequestError as exc:
            status = get_status_code(exc)
            body_preview = _format_request_error_body(exc)
            body_suffix = f" | {body_preview}" if body_preview else ""
            if status == 400 and accelerator != Accelerator.NONE:
                return {
                    "ok": False,
                    "error": (
                        f"Backend rejected accelerator '{accelerator.value}' (HTTP 400): "
                        f"account may lack quota or entitlement.{body_suffix}"
                    ),
                }
            return {
                "ok": False,
                "error": f"HTTP {status or '?'}: {exc}{body_suffix}",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        except SystemExit as exc:
            return {"ok": False, "error": f"Colab authentication or CLI exited ({exc.code})"}

        is_new_post = isinstance(res, PostAssignmentResponse)
        proxy_info = getattr(res, "runtime_proxy_info", None)
        proxy_token = proxy_info.token if proxy_info is not None else getattr(res, "runtime_proxy_token", "")
        proxy_url = proxy_info.url if proxy_info is not None else ""
        token_expires_at = proxy_info.expires_at() if proxy_info is not None and hasattr(proxy_info, "expires_at") else None
        endpoint = res.endpoint

        if not is_new_post:
            actual_hw = target_hw
            try:
                assignments = bound_client.list_assignments()
                matched = next((a for a in assignments if a.endpoint == endpoint), None)
                if matched is not None:
                    actual_hw = (
                        "CPU"
                        if matched.accelerator.value == "NONE"
                        else matched.accelerator.value
                    )
                    if not proxy_token and getattr(matched, "runtime_proxy_info", None):
                        proxy_info = matched.runtime_proxy_info
                        proxy_token = proxy_info.token
                        proxy_url = proxy_info.url
                        token_expires_at = proxy_info.expires_at()
            except Exception:
                pass

            if not _hardware_matches_target(actual_hw, target_hw):
                return {
                    "ok": False,
                    "error": (
                        f"目标笔记本已绑定运行中的 {actual_hw} 会话 ({endpoint})，与本次目标 {target_hw} 不一致；"
                        "请先断开该笔记本的旧运行时或更换目标笔记本链接。"
                    ),
                }
            if before_endpoints and endpoint in before_endpoints and not reuse_existing:
                return {
                    "ok": False,
                    "error": (
                        f"目标笔记本已存在活跃的 {actual_hw} 会话 ({endpoint})；"
                        "同一笔记本同时只能绑定一个运行时，请开启「复用已有会话」、先停止旧会话，或更换目标笔记本链接。"
                    ),
                }

        reg_ok, kernel_id, jsess_id, reg_detail = register_jupyter_session(
            proxy_url,
            proxy_token,
            file_id=target.file_id,
            title=target.title,
            http_session=http_session,
        )

        # Refresh existing session_name BEFORE writing so reused endpoints never duplicate in sessions.json
        try:
            if state_obj is not None and hasattr(state_obj, "store"):
                existing_local = state_obj.store.list()
                for s_name, s_state in existing_local.items():
                    if getattr(s_state, "endpoint", None) == endpoint:
                        name = s_name
                        break
        except Exception:
            pass

        machine_shape_name = (
            Shape.HIGH_RAM.name if shape == Shape.HIGH_RAM else Shape.STANDARD.name
        )
        _save_local_session_state(
            state_obj,
            session_name=name,
            token=proxy_token,
            proxy_url=proxy_url,
            endpoint=endpoint,
            token_expires_at=token_expires_at,
            variant_val=variant.value,
            accelerator_val=accelerator.value,
            machine_shape_name=machine_shape_name,
            kernel_id=kernel_id,
        )

        binding = SessionBinding(
            endpoint=endpoint,
            session_name=name,
            hardware=target_hw,
            canonical_url=target.canonical_url,
            notebook_url=(notebook_url or target.canonical_url).strip() or target.canonical_url,
            file_id=target.file_id,
            nbh=target.nbh,
            session_path=target.session_path,
            kernel_id=kernel_id,
            jupyter_session_id=jsess_id,
            bound_at=datetime.now(_BJT).strftime("%Y-%m-%d %H:%M:%S"),
        )
        save_session_binding(binding, path=bindings_path)

        if sys.stdout is not None:
            try:
                print("[colab] Session READY.", flush=True)
            except OSError:
                pass

        return {
            "ok": True,
            "session_name": name,
            "endpoint": endpoint,
            "hardware": target_hw,
            "canonical_url": target.canonical_url,
            "file_id": target.file_id,
            "nbh": target.nbh,
            "session_path": target.session_path,
            "session_registered": reg_ok,
            "session_register_detail": _redact_token(reg_detail, proxy_token),
            "kernel_id": kernel_id,
            "jupyter_session_id": jsess_id,
        }
    finally:
        if own_state and state_obj is not None:
            _close_response_safely(getattr(getattr(state_obj, "_client", None), "session", None))
            state_obj._client = None


def ensure_bound_session_registered(
    *,
    endpoint: str,
    notebook_url: str | None = None,
    authuser: str = "",
    auth: str | None = None,
    config_path: str | None = None,
    bindings_path: Path | None = None,
    state_obj: Any = None,
    client_override: Any = None,
    http_session: Any = None,
) -> dict[str, Any]:
    """Ensure `/api/sessions` is registered on `endpoint` before opening in browser."""
    clean_ep = endpoint.strip()
    if not clean_ep:
        return {"ok": False, "error": "endpoint 不能为空"}

    stored = get_session_binding(clean_ep, path=bindings_path)
    target_source_url = notebook_url or (stored.canonical_url if stored else None)
    target = parse_colab_notebook_target(target_source_url, authuser=authuser)
    if not target.file_id or not target.nbh or not target.session_path:
        return {
            "ok": False,
            "error": "无法解析目标笔记本 fileId，跳过会话注册。",
        }

    own_state = state_obj is None and client_override is None
    if own_state:
        state_obj = _init_colab_state(auth=auth, config_path=config_path)

    try:
        client = client_override if client_override is not None else state_obj.client
        try:
            assignments = client.list_assignments()
        except Exception as exc:
            return {"ok": False, "error": f"查询服务端分配列表失败: {exc}"}
        except SystemExit as exc:
            return {"ok": False, "error": f"Colab CLI exited ({exc.code})"}

        matched = next((a for a in assignments if a.endpoint == clean_ep), None)
        if matched is None:
            return {"ok": False, "error": f"服务端未找到活跃端点 {clean_ep}"}

        proxy_url = matched.runtime_proxy_info.url
        proxy_token = matched.runtime_proxy_info.token
        reg_ok, kernel_id, jsess_id, reg_detail = register_jupyter_session(
            proxy_url,
            proxy_token,
            file_id=target.file_id,
            title=target.title,
            http_session=http_session,
        )

        hw_val = (
            "CPU"
            if matched.accelerator.value == "NONE"
            else matched.accelerator.value
        )
        resolved_name = stored.session_name if stored and stored.session_name else ""
        try:
            if state_obj is not None and hasattr(state_obj, "store"):
                local_sessions = state_obj.store.list()
                for s_name, s_state in local_sessions.items():
                    if s_state.endpoint == clean_ep:
                        resolved_name = s_name
                        if kernel_id and s_state.kernel_id != kernel_id:
                            s_state.kernel_id = kernel_id
                            state_obj.store.add(s_state)
                        break
                if not resolved_name:
                    resolved_name = clean_ep
        except Exception:
            pass

        binding = SessionBinding(
            endpoint=clean_ep,
            session_name=resolved_name or clean_ep,
            hardware=hw_val,
            canonical_url=target.canonical_url,
            notebook_url=(notebook_url or (stored.notebook_url if stored else target.canonical_url)),
            file_id=target.file_id,
            nbh=target.nbh,
            session_path=target.session_path,
            kernel_id=kernel_id or (stored.kernel_id if stored else None),
            jupyter_session_id=jsess_id or (stored.jupyter_session_id if stored else None),
            bound_at=datetime.now(_BJT).strftime("%Y-%m-%d %H:%M:%S"),
        )
        save_session_binding(binding, path=bindings_path)

        return {
            "ok": True,
            "endpoint": clean_ep,
            "session_name": binding.session_name,
            "canonical_url": target.canonical_url,
            "file_id": target.file_id,
            "nbh": target.nbh,
            "session_registered": reg_ok,
            "session_register_detail": _redact_token(reg_detail, proxy_token),
            "kernel_id": kernel_id,
            "jupyter_session_id": jsess_id,
        }
    finally:
        if own_state and state_obj is not None:
            _close_response_safely(getattr(getattr(state_obj, "_client", None), "session", None))
            state_obj._client = None


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Colab native notebook binding helper (nbh + /api/sessions)."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--assign", action="store_true", help="Assign bound GPU/TPU/CPU")
    mode.add_argument(
        "--ensure-session",
        action="store_true",
        help="Ensure `/api/sessions` is registered for an existing endpoint",
    )

    parser.add_argument("--gpu", default="")
    parser.add_argument("--session-name", default=None)
    parser.add_argument("--high-mem", action="store_true")
    parser.add_argument("--notebook-url", default=None)
    parser.add_argument("--authuser", default="")
    parser.add_argument("--auth", default=None)
    parser.add_argument("--config", default=None)
    parser.add_argument("--before-endpoints", default="")
    parser.add_argument("--reuse-existing", action="store_true")
    parser.add_argument("--endpoint", default="")
    parser.add_argument("--bindings-path", default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Subprocess CLI entry point used by `colab_gpu_grabber.py`."""
    _configure_stdio_utf8()
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    bindings_path = Path(args.bindings_path) if args.bindings_path else None

    try:
        if args.assign:
            if not args.gpu.strip():
                result: dict[str, Any] = {"ok": False, "error": "--assign requires --gpu"}
            else:
                before_set = {
                    ep.strip()
                    for ep in args.before_endpoints.split(",")
                    if ep.strip()
                }
                result = allocate_bound_session(
                    gpu=args.gpu,
                    session_name=args.session_name,
                    high_mem=args.high_mem,
                    notebook_url=args.notebook_url,
                    authuser=args.authuser,
                    auth=args.auth,
                    config_path=args.config,
                    before_endpoints=before_set or None,
                    reuse_existing=args.reuse_existing,
                    bindings_path=bindings_path,
                )
        else:
            result = ensure_bound_session_registered(
                endpoint=args.endpoint,
                notebook_url=args.notebook_url,
                authuser=args.authuser,
                auth=args.auth,
                config_path=args.config,
                bindings_path=bindings_path,
            )
    except Exception as exc:
        result = {"ok": False, "error": str(exc)}

    line = f"{BINDER_JSON_MARKER}{json.dumps(result, ensure_ascii=False)}"
    if sys.stdout is not None:
        try:
            print(line, flush=True)
        except OSError:
            pass
    if not result.get("ok") and sys.stderr is not None:
        err_msg = str(result.get("error", "Unknown error"))
        try:
            print(err_msg, file=sys.stderr, flush=True)
        except OSError:
            pass
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
