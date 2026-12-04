#!/usr/bin/env python3
"""Automated notebook execution via `colab exec` (kernel) and browser Tampermonkey userscript.

All top-level imports belong to the Python standard library so helper functions
can be imported safely without circular imports or tkinter dependencies.
`colab_gpu_grabber` and `colab_grab_guard` are imported lazily when running commands.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any, Callable, Mapping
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


def build_colab_autorun_userscript() -> str:
    """Generate a complete Tampermonkey/Violentmonkey `.user.js` auto-run & keep-alive script for Colab."""
    return r"""// ==UserScript==
// @name         Colab Auto Run All Cells & Keep-Alive
// @namespace    https://github.com/colab-auto/autorun
// @version      1.2.0
// @description  Detect #colab_auto_run=1 in Google Colab URLs, clear it, wait up to 60s, run all cells once, and maintain CAPTCHA-safe keep-alive.
// @match        https://colab.research.google.com/*
// @match        https://colab.sandbox.google.com/*
// @run-at       document-start
// @grant        none
// ==/UserScript==

(function () {
  'use strict';

  const HASH_KEY = 'colab_auto_run';
  const MAX_WAIT_MS = 60000;
  const CONNECT_GRACE_MS = 6000;
  const POLL_INTERVAL_MS = 500;
  const MENU_RENDER_DELAY_MS = 220;
  const KEEP_ALIVE_MIN_MS = 55000;
  const KEEP_ALIVE_MAX_MS = 70000;
  const RECONNECT_COOLDOWN_MS = 120000;
  const LOG_PREFIX = '[colab-auto]';

  let pollTimer = null;
  let settleTimer = null;
  let menuTimer = null;
  let keepAliveTimer = null;
  let keepAliveStarted = false;
  let captchaWarned = false;
  let lastReconnectAt = 0;
  let cycleGeneration = 0;

  function hasAutorunFlag(hashStr) {
    if (!hashStr) return false;
    const raw = hashStr.startsWith('#') ? hashStr.slice(1) : hashStr;
    return raw.split('&').some((part) => part === `${HASH_KEY}=1`);
  }

  function stripAutorunFlagFromUrl() {
    try {
      const rawHash = window.location.hash.startsWith('#')
        ? window.location.hash.slice(1)
        : window.location.hash;
      const kept = rawHash
        .split('&')
        .filter((part) => part && part.split('=', 1)[0] !== HASH_KEY);
      const newHash = kept.length > 0 ? `#${kept.join('&')}` : '';
      const cleanUrl = `${window.location.pathname}${window.location.search}${newHash}`;
      window.history.replaceState(null, '', cleanUrl);
    } catch (err) {
      console.warn(LOG_PREFIX, 'Failed to clear hash flag via history.replaceState:', err);
    }
  }

  function queryAllDeep(selector, root) {
    const startNode = root || document;
    const results = [];
    const seen = new Set();
    const stack = [startNode];

    while (stack.length > 0) {
      const node = stack.pop();
      if (!node || seen.has(node)) continue;
      seen.add(node);

      if (typeof node.querySelectorAll === 'function') {
        try {
          const matches = node.querySelectorAll(selector);
          for (const el of matches) {
            if (!results.includes(el)) {
              results.push(el);
            }
          }
        } catch (_err) {
          // Ignore unsupported selector syntax on transient nodes.
        }
      }

      if (node.shadowRoot && !seen.has(node.shadowRoot)) {
        stack.push(node.shadowRoot);
      }

      const children = node.children || (node.childNodes ? Array.from(node.childNodes) : []);
      for (let i = children.length - 1; i >= 0; i--) {
        const child = children[i];
        if (child && child.nodeType === 1 && !seen.has(child)) {
          stack.push(child);
        }
      }
    }
    return results;
  }

  function queryDeep(selector, root) {
    const all = queryAllDeep(selector, root);
    return all.length > 0 ? all[0] : null;
  }

  function collectTextDeep(el) {
    if (!el) return '';
    const chunks = [];
    const seen = new Set();
    const stack = [el];

    while (stack.length > 0) {
      const node = stack.pop();
      if (!node || seen.has(node)) continue;
      seen.add(node);

      if (node.nodeType === 3) {
        if (node.textContent) chunks.push(node.textContent);
        continue;
      }

      if (typeof node.getAttribute === 'function') {
        const aria = node.getAttribute('aria-label');
        if (aria) chunks.push(aria);
      }

      if (node.shadowRoot && !seen.has(node.shadowRoot)) {
        stack.push(node.shadowRoot);
      }
      if (node.childNodes) {
        for (let i = node.childNodes.length - 1; i >= 0; i--) {
          stack.push(node.childNodes[i]);
        }
      }
    }
    return chunks.join(' ').replace(/\s+/g, ' ').trim();
  }

  function isElementVisible(el) {
    if (!el) return false;
    if (typeof el.hasAttribute === 'function' && (el.hasAttribute('open') || el.hasAttribute('opened'))) {
      return true;
    }
    if ((el.offsetWidth || 0) > 0 || (el.offsetHeight || 0) > 0) {
      return true;
    }
    if (typeof el.getClientRects === 'function') {
      return el.getClientRects().length > 0;
    }
    return false;
  }

  function clearActiveTimers() {
    if (pollTimer !== null) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
    if (settleTimer !== null) {
      window.clearTimeout(settleTimer);
      settleTimer = null;
    }
    if (menuTimer !== null) {
      window.clearTimeout(menuTimer);
      menuTimer = null;
    }
  }

  function dispatchCtrlF9() {
    const target =
      document.activeElement || document.body || document.documentElement || document;
    const isMac = /mac/i.test(navigator.platform || navigator.userAgent || '');
    const evtInit = {
      key: 'F9',
      code: 'F9',
      keyCode: 120,
      which: 120,
      ctrlKey: !isMac,
      metaKey: isMac,
      bubbles: true,
      cancelable: true,
      composed: true,
    };
    target.dispatchEvent(new KeyboardEvent('keydown', evtInit));
  }

  function tryClickRunAllAsync(generation, onDone) {
    const directBtn = queryDeep(
      '[command="runall"], colab-run-all, #run-all-menu-item, [aria-label*="Run all" i], [aria-label*="全部运行"]'
    );
    if (directBtn && typeof directBtn.click === 'function') {
      directBtn.click();
      onDone('direct-element');
      return;
    }

    const runtimeMenu = queryDeep('#runtime-menu-button');
    if (runtimeMenu && typeof runtimeMenu.click === 'function') {
      runtimeMenu.click();
      menuTimer = window.setTimeout(() => {
        menuTimer = null;
        if (generation !== cycleGeneration) return;
        const items = queryAllDeep('paper-item, md-menu-item, [role="menuitem"]');
        const runAllItem = items.find((el) => {
          const txt = collectTextDeep(el);
          return /run\s*all|全部运行/i.test(txt);
        });
        if (runAllItem && typeof runAllItem.click === 'function') {
          runAllItem.click();
          onDone('runtime-menu');
          return;
        }
        runtimeMenu.click();
        onDone('');
      }, MENU_RENDER_DELAY_MS);
      return;
    }

    onDone('');
  }

  function startAutorunCycle() {
    clearActiveTimers();
    cycleGeneration += 1;
    const generation = cycleGeneration;
    let triggered = false;
    let editorSeenAt = 0;
    const deadline = Date.now() + MAX_WAIT_MS;

    console.log(
      LOG_PREFIX,
      'Detected colab_auto_run=1; waiting for Colab editor/runtime readiness (up to 60s)...'
    );

    function isEditorReady(nowMs) {
      if (!document.body) return false;

      const hasEditor = Boolean(
        queryDeep(
          'colab-run-button, colab-cell, .cell, [command="runall"], #runtime-menu-button'
        )
      );
      if (!hasEditor) return false;

      if (editorSeenAt === 0) {
        editorSeenAt = nowMs;
      }

      const connectBtn = queryDeep('colab-connect-button');
      const connectText = collectTextDeep(connectBtn).toLowerCase();
      if (
        connectText &&
        (connectText.includes('connecting') ||
          connectText.includes('initializing') ||
          connectText.includes('allocating') ||
          connectText.includes('reconnecting') ||
          connectText.includes('正在连接') ||
          connectText.includes('正在初始化') ||
          connectText.includes('分配中') ||
          connectText.includes('重新连接'))
      ) {
        return false;
      }

      const usageDisplay = queryDeep('colab-usage-display');
      const hasConnectedIndicator =
        Boolean(usageDisplay) ||
        /\bram\b|\bdisk\b|磁盘|已连接|\bconnected\b/i.test(connectText);
      if (hasConnectedIndicator) {
        return true;
      }

      return nowMs - editorSeenAt >= CONNECT_GRACE_MS;
    }

    function triggerOnce() {
      if (triggered || generation !== cycleGeneration) return;
      triggered = true;
      tryClickRunAllAsync(generation, (method) => {
        if (generation !== cycleGeneration) return;
        if (method) {
          console.log(LOG_PREFIX, `Triggered Run All via ${method}.`);
          return;
        }
        dispatchCtrlF9();
        console.log(LOG_PREFIX, 'Triggered Run All via Ctrl+F9 keyboard shortcut.');
      });
    }

    pollTimer = window.setInterval(() => {
      if (triggered || generation !== cycleGeneration) {
        clearActiveTimers();
        return;
      }
      const nowMs = Date.now();
      if (isEditorReady(nowMs)) {
        window.clearInterval(pollTimer);
        pollTimer = null;
        settleTimer = window.setTimeout(() => {
          settleTimer = null;
          triggerOnce();
        }, 800);
        return;
      }
      if (nowMs >= deadline) {
        window.clearInterval(pollTimer);
        pollTimer = null;
        console.warn(
          LOG_PREFIX,
          'Timed out waiting 60s for Colab UI; attempting Ctrl+F9 fallback once.'
        );
        triggerOnce();
      }
    }, POLL_INTERVAL_MS);
  }

  function hasCaptchaChallenge() {
    const captchaNodes = queryAllDeep(
      'iframe[src*="recaptcha" i], iframe[src*="hcaptcha" i], iframe[src*="turnstile" i], .g-recaptcha, [aria-label*="captcha" i], [id*="recaptcha" i]'
    );
    if (captchaNodes.some((el) => isElementVisible(el))) {
      return true;
    }
    const dialogs = queryAllDeep(
      'mwc-dialog[open], paper-dialog, md-dialog[open], [role="dialog"]'
    );
    return dialogs.some((dlg) => {
      if (!isElementVisible(dlg)) return false;
      const txt = collectTextDeep(dlg);
      return /recaptcha|hcaptcha|turnstile|verify you are human|人机身份验证|进行人机验证/i.test(txt);
    });
  }

  function runKeepAliveTick() {
    if (!document.body) return;

    if (hasCaptchaChallenge()) {
      if (!captchaWarned) {
        captchaWarned = true;
        console.warn(
          LOG_PREFIX,
          'CAPTCHA or human verification detected; pausing keep-alive actions for manual completion.'
        );
      }
      return;
    }
    captchaWarned = false;

    const activityTarget = queryDeep('#top-toolbar') || document.body;
    if (activityTarget && typeof activityTarget.dispatchEvent === 'function') {
      try {
        activityTarget.dispatchEvent(
          new MouseEvent('mousemove', {
            bubbles: true,
            cancelable: false,
            clientX: 12,
            clientY: 12,
          })
        );
        if (typeof PointerEvent === 'function') {
          activityTarget.dispatchEvent(
            new PointerEvent('pointermove', {
              bubbles: true,
              cancelable: false,
              clientX: 12,
              clientY: 12,
            })
          );
        }
      } catch (_err) {
        // Ignore transient synthetic mouse event failures.
      }
    }

    const dialogs = queryAllDeep(
      'mwc-dialog[open], paper-dialog[opened], paper-dialog:not([aria-hidden="true"]), md-dialog[open], [role="dialog"]'
    );
    for (const dlg of dialogs) {
      if (!isElementVisible(dlg)) continue;
      const dlgText = collectTextDeep(dlg);
      if (/recaptcha|hcaptcha|turnstile|captcha|verify you are human|人机/i.test(dlgText)) {
        continue;
      }
      if (!/still there|inactivity|长时间未操作|仍然在线|还在吗/i.test(dlgText)) {
        continue;
      }
      const btn = queryAllDeep(
        'button, mwc-button, md-filled-button, md-text-button, paper-button, [role="button"]',
        dlg
      ).find((candidate) => {
        const label = collectTextDeep(candidate);
        return /^(ok|yes|continue|keep|确定|继续|仍在|确认)$/i.test(label);
      });
      if (btn && typeof btn.click === 'function') {
        btn.click();
        console.log(LOG_PREFIX, 'Handled Colab inactivity keep-alive prompt.');
        break;
      }
    }

    const connectBtn = queryDeep('colab-connect-button');
    if (connectBtn) {
      const connectText = collectTextDeep(connectBtn);
      const nowMs = Date.now();
      if (
        /^\s*(reconnect|重新连接)\s*$/i.test(connectText) &&
        nowMs - lastReconnectAt >= RECONNECT_COOLDOWN_MS
      ) {
        lastReconnectAt = nowMs;
        const clickTarget = queryDeep('button, #connect, mwc-button', connectBtn) || connectBtn;
        if (clickTarget && typeof clickTarget.click === 'function') {
          clickTarget.click();
          console.log(LOG_PREFIX, 'Clicked Colab Reconnect button during keep-alive check.');
        }
      }
    }
  }

  function startBrowserKeepAlive() {
    if (keepAliveStarted) return;
    keepAliveStarted = true;

    function scheduleNext() {
      if (!keepAliveStarted) return;
      const span = KEEP_ALIVE_MAX_MS - KEEP_ALIVE_MIN_MS;
      const delay = KEEP_ALIVE_MIN_MS + Math.floor(Math.random() * (span + 1));
      keepAliveTimer = window.setTimeout(() => {
        keepAliveTimer = null;
        if (!keepAliveStarted) return;
        try {
          runKeepAliveTick();
        } catch (err) {
          console.warn(LOG_PREFIX, 'Keep-alive tick error:', err);
        }
        scheduleNext();
      }, delay);
    }

    window.__colabAutoKeepAliveStop = function () {
      keepAliveStarted = false;
      if (keepAliveTimer !== null) {
        window.clearTimeout(keepAliveTimer);
        keepAliveTimer = null;
      }
      console.log(LOG_PREFIX, 'Stopped browser keep-alive.');
    };

    scheduleNext();
  }

  function handleCurrentHash() {
    if (!hasAutorunFlag(window.location.hash)) {
      return;
    }
    stripAutorunFlagFromUrl();
    startAutorunCycle();
  }

  window.addEventListener('hashchange', handleCurrentHash);
  handleCurrentHash();
  startBrowserKeepAlive();
})();
"""


def export_autorun_userscript(dest_path: Path | str) -> Path:
    """Atomically write the Tampermonkey `.user.js` auto-run script to `dest_path`."""
    target = Path(dest_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    content = build_colab_autorun_userscript()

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


def _build_remote_notebook_exec_code(remote_path: str) -> str:
    """Generate Python stdin code to execute a remote `.ipynb` or `.py` inside Colab VM."""
    path_lit = json.dumps(remote_path)
    return (
        "import json, os, runpy, sys\n"
        f"_nb_path = {path_lit}\n"
        "if not os.path.isfile(_nb_path):\n"
        "    print(f'__COLAB_NB_ERROR__:not_found:{_nb_path}', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "if _nb_path.lower().endswith('.py'):\n"
        "    try:\n"
        "        runpy.run_path(_nb_path, run_name='__main__')\n"
        "    except SystemExit as _exc:\n"
        "        if _exc.code not in (None, 0):\n"
        "            print(f'__COLAB_NB_ERROR__:py:{_exc}', file=sys.stderr)\n"
        "            sys.exit(1)\n"
        "    except Exception as _exc:\n"
        "        print(f'__COLAB_NB_ERROR__:py:{_exc}', file=sys.stderr)\n"
        "        sys.exit(1)\n"
        "    print('__COLAB_NB_OK__:py')\n"
        "else:\n"
        "    with open(_nb_path, 'r', encoding='utf-8') as _fp:\n"
        "        _nb = json.load(_fp)\n"
        "    _cells = _nb.get('cells') or []\n"
        "    _ran = 0\n"
        "    for _idx, _cell in enumerate(_cells, start=1):\n"
        "        if not isinstance(_cell, dict) or _cell.get('cell_type') != 'code':\n"
        "            continue\n"
        "        _raw_src = _cell.get('source', '')\n"
        "        _src = ''.join(_raw_src) if isinstance(_raw_src, list) else str(_raw_src)\n"
        "        if not _src.strip():\n"
        "            continue\n"
        "        _ran += 1\n"
        "        _res = get_ipython().run_cell(_src, store_history=False)\n"
        "        _err = getattr(_res, 'error_before_exec', None) or getattr(_res, 'error_in_exec', None)\n"
        "        if _err is not None or not getattr(_res, 'success', True):\n"
        "            print(f'__COLAB_NB_ERROR__:cell_{_idx}:{_err}', file=sys.stderr)\n"
        "            sys.exit(1)\n"
        "    print(f'__COLAB_NB_OK__:{_ran}')\n"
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
) -> NotebookRunResult:
    """Execute `colab exec ...` via `run_subprocess_managed` (real) or mock `runner`."""
    import colab_grab_guard as guard
    import colab_gpu_grabber as grabber

    cmd = grabber.build_colab_cmd(colab_bin, sub_args, global_opts)
    exec_timeout_val = max(0.0, float(timeout))
    proc_timeout = max(30.0, exec_timeout_val + 30.0)

    try:
        if runner is subprocess.run:
            proc = guard.run_subprocess_managed(
                cmd,
                env=env,
                timeout=proc_timeout,
                input_text=input_text,
                creationflags=grabber._subprocess_creationflags(subprocess.run),
                stop_event=stop_event,
            )
        else:
            kwargs: dict[str, Any] = {
                "env": dict(env),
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
    except subprocess.TimeoutExpired:
        return NotebookRunResult(
            ok=False,
            mode="kernel",
            source=source,
            detail=f"自动执行笔记本超时 ({exec_timeout_val:g}s)",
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
        return NotebookRunResult(
            ok=True,
            mode="kernel",
            source=source,
            detail=summary,
            cells_hint=cells_hint,
        )

    return NotebookRunResult(
        ok=False,
        mode="kernel",
        source=source,
        detail=f"colab exec 退出码 {proc.returncode}: {summary}",
        cells_hint=cells_hint,
    )


def run_notebook_on_session(
    colab_bin: str,
    session_name: str,
    env: Mapping[str, str],
    global_opts: Any = None,
    *,
    notebook_path: str = "",
    notebook_url: str | None = None,
    timeout: float = 300.0,
    clock: Callable[[], datetime] = _now_bjt,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
    log_callback: Callable[[str, str], None] | None = None,
    stop_event: Any = None,
) -> NotebookRunResult:
    """Resolve and run a notebook (VM path, local `.ipynb`/`.py`, GitHub, or Drive) on `session_name`."""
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
    path_raw = notebook_path.strip() if isinstance(notebook_path, str) else ""

    # 1. Remote VM path (/content/... or /drive/...)
    if path_raw.startswith(("/content/", "/drive/")):
        grabber.log(
            f"[AutoRun] 正在通过内核执行远端 VM 笔记本/脚本 {path_raw} ({target})...",
            clock=clock,
            log_callback=log_callback,
        )
        stdin_code = _build_remote_notebook_exec_code(path_raw)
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
        )
        grabber.log(
            f"[AutoRun] 远端执行{'成功' if res.ok else '失败'}: {res.detail}",
            clock=clock,
            level="INFO" if res.ok else "WARN",
            log_callback=log_callback,
        )
        return res

    # 2 & 3. Local file path (.ipynb copied to temp dir; .py executed directly)
    if path_raw:
        local_path = Path(path_raw)
        if not local_path.is_file():
            msg = f"指定的本地笔记本或脚本不存在: {local_path}"
            grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
            return NotebookRunResult(ok=False, mode="kernel", source="local_file", detail=msg)

        if local_path.suffix.lower() == ".ipynb":
            cells_hint = _count_local_ipynb_cells(local_path)
            grabber.log(
                f"[AutoRun] 正在隔离临时副本并执行本地笔记本 {local_path} ({target})...",
                clock=clock,
                log_callback=log_callback,
            )
            with tempfile.TemporaryDirectory(prefix="colab_nb_") as tmpdir:
                tmp_nb = Path(tmpdir) / local_path.name
                shutil.copy2(local_path, tmp_nb)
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
        )
        grabber.log(
            f"[AutoRun] 本地脚本执行{'成功' if res.ok else '失败'}: {res.detail}",
            clock=clock,
            level="INFO" if res.ok else "WARN",
            log_callback=log_callback,
        )
        return res

    # 4. Empty notebook_path -> resolve from notebook_url (GitHub raw / Google Drive / fallback)
    url_raw = notebook_url.strip() if isinstance(notebook_url, str) else ""
    if not url_raw:
        msg = (
            "未指定可自动执行的笔记本路径或链接：请选择本地 .ipynb/.py 文件、"
            "填写 VM 路径（/content/... 或 /drive/...）、使用公开 GitHub 链接，"
            "或切换为「浏览器油猴脚本」自动运行模式。"
        )
        grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
        return NotebookRunResult(ok=False, mode="kernel", source="none", detail=msg)

    raw_github_url = _resolve_github_raw_url(url_raw)
    if raw_github_url:
        dl_timeout = min(30.0, max(5.0, timeout_val or 30.0))
        grabber.log(
            f"[AutoRun] 正在拉取 GitHub 笔记本 {raw_github_url}...",
            clock=clock,
            log_callback=log_callback,
        )
        with tempfile.TemporaryDirectory(prefix="colab_nb_") as tmpdir:
            raw_name = Path(urlsplit(raw_github_url).path).name or "notebook.ipynb"
            name_part = _sanitize_temp_filename(raw_name, fallback="notebook.ipynb")
            if not name_part.lower().endswith(".ipynb"):
                name_part = f"{name_part}.ipynb"
            dest_file = Path(tmpdir) / name_part
            dl_ok, dl_detail = _download_notebook_to_temp(
                raw_github_url,
                dest_file,
                timeout=dl_timeout,
                urlopen_fn=urlopen_fn,
            )
            if not dl_ok:
                msg = f"下载 GitHub 笔记本失败 ({raw_github_url}): {dl_detail}"
                grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
                return NotebookRunResult(ok=False, mode="kernel", source="github", detail=msg)
            res = _exec_colab_subcommand(
                colab_bin,
                ["exec", "-s", target, "-f", str(dest_file), "--timeout", timeout_arg],
                env,
                global_opts,
                timeout=timeout_val,
                input_text=None,
                source="github",
                cells_hint=dl_detail,
                runner=runner,
                stop_event=stop_event,
            )
        grabber.log(
            f"[AutoRun] GitHub 笔记本执行{'成功' if res.ok else '失败'}: {res.detail}",
            clock=clock,
            level="INFO" if res.ok else "WARN",
            log_callback=log_callback,
        )
        return res

    drive_id = _extract_drive_file_id(url_raw)
    if drive_id:
        direct_url = f"https://drive.google.com/uc?export=download&id={quote(drive_id, safe='')}"
        dl_timeout = min(30.0, max(5.0, timeout_val or 30.0))
        grabber.log(
            f"[AutoRun] 正在尝试获取 Google Drive 笔记本 ({drive_id})...",
            clock=clock,
            log_callback=log_callback,
        )
        with tempfile.TemporaryDirectory(prefix="colab_nb_") as tmpdir:
            safe_drive_name = _sanitize_temp_filename(f"{drive_id}.ipynb", fallback="drive_notebook.ipynb")
            if not safe_drive_name.lower().endswith(".ipynb"):
                safe_drive_name = f"{safe_drive_name}.ipynb"
            dest_file = Path(tmpdir) / safe_drive_name
            dl_ok, dl_detail = _download_notebook_to_temp(
                direct_url,
                dest_file,
                timeout=dl_timeout,
                urlopen_fn=urlopen_fn,
            )
            if not dl_ok:
                msg = (
                    "无法直接下载私有 Google Drive 笔记本（受 google-colab-cli 的 drive.file 权限策略限制，"
                    "直链返回登录页或 403/404）。可行办法：1) 选择本地 .ipynb 副本路径；"
                    "2) 开启挂载 Drive 并填写远端 VM 路径（如 /content/drive/MyDrive/xxx.ipynb）；"
                    "3) 切换为「浏览器油猴脚本」自动运行模式并安装 .user.js。"
                    f"（详情: {dl_detail}）"
                )
                grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
                return NotebookRunResult(ok=False, mode="kernel", source="drive", detail=msg)

            res = _exec_colab_subcommand(
                colab_bin,
                ["exec", "-s", target, "-f", str(dest_file), "--timeout", timeout_arg],
                env,
                global_opts,
                timeout=timeout_val,
                input_text=None,
                source="drive",
                cells_hint=dl_detail,
                runner=runner,
                stop_event=stop_event,
            )
        grabber.log(
            f"[AutoRun] Google Drive 笔记本执行{'成功' if res.ok else '失败'}: {res.detail}",
            clock=clock,
            level="INFO" if res.ok else "WARN",
            log_callback=log_callback,
        )
        return res

    msg = (
        f"当前笔记本链接暂不支持从内核自动拉取执行 ({url_raw})；"
        "请填写本地 .ipynb/.py 文件路径、VM 内路径（/content/... 或 /drive/...）、"
        "GitHub Colab 链接，或切换为「浏览器油猴脚本」模式。"
    )
    grabber.log(f"[AutoRun] {msg}", clock=clock, level="WARN", log_callback=log_callback)
    return NotebookRunResult(ok=False, mode="kernel", source="unsupported_url", detail=msg)
