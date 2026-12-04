#!/usr/bin/env python3
"""Anti-flag pacing, error classification, per-GPU cooldown, and managed subprocess execution.

Pure Python standard library module (must not import tkinter or sibling colab_* modules)
to avoid circular imports and keep unit testing isolated.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import random
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterable, Mapping

ERROR_KINDS: tuple[str, ...] = (
    "auth",
    "rate_limit",
    "too_many_sessions",
    "not_entitled",
    "notebook_conflict",
    "capacity",
    "other",
)

_AUTH_PATTERNS: tuple[str, ...] = (
    "invalid_grant",
    "refresherror",
    "401 unauthorized",
    "403 forbidden",
    "http 401",
    "http 403",
    "unauthenticated",
    "not authenticated",
    "please visit this url",
    "authorization code",
    "eoferror",
    "application default credentials",
    "default credentials were not found",
    "no valid default credentials",
    "set-up-adc",
    "认证失败",
    "未登录",
)

_RATE_LIMIT_PATTERNS: tuple[str, ...] = (
    "429",
    "too many requests",
    "rate limit",
    "usage limit",
    "cannot currently connect to a gpu",
    "quota exceeded",
    "captcha",
    "verify you are human",
    "abuse",
    "blocked",
)

_NOTEBOOK_CONFLICT_PATTERNS: tuple[str, ...] = (
    "目标笔记本已绑定运行中的",
    "目标笔记本已存在活跃的",
)

_NOT_ENTITLED_PATTERNS: tuple[str, ...] = (
    "http 400",
    "rejected accelerator",
    "lack quota or entitlement",
    "entitlement",
)

_TOO_MANY_SESSIONS_PATTERNS: tuple[str, ...] = (
    "412",
    "precondition failed",
    "too many active sessions",
    "toomanyassignmentserror",
)

_CAPACITY_PATTERNS: tuple[str, ...] = (
    "502",
    "503",
    "504",
    "temporarily unavailable",
    "capacity",
    "no backend",
)

_HOUR_WINDOW_SEC = 3600.0


def classify_assign_error(detail: str) -> str:
    """Classify an allocation failure message into one of `ERROR_KINDS`."""
    if not isinstance(detail, str) or not detail.strip():
        return "other"
    lowered = detail.lower()
    if any(pat in lowered for pat in _AUTH_PATTERNS):
        return "auth"
    if any(pat in lowered for pat in _NOTEBOOK_CONFLICT_PATTERNS):
        return "notebook_conflict"
    if any(pat in lowered for pat in _RATE_LIMIT_PATTERNS):
        return "rate_limit"
    if any(pat in lowered for pat in _NOT_ENTITLED_PATTERNS):
        return "not_entitled"
    if any(pat in lowered for pat in _TOO_MANY_SESSIONS_PATTERNS):
        return "too_many_sessions"
    if any(pat in lowered for pat in _CAPACITY_PATTERNS):
        return "capacity"
    return "other"


@dataclass(frozen=True)
class PacerDecision:
    """Budget and backoff check outcome from `GrabPacer.check_budget`."""

    allow: bool
    wait_seconds: float
    reason: str
    abort_round: bool = False


class GrabPacer:
    """Bounded-memory pacer for anti-flag throttling, adaptive backoff, and per-GPU cooldown."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        inter_gpu_delay_sec: float = 2.5,
        adaptive_backoff: bool = True,
        max_backoff_sec: float = 300.0,
        gpu_cooldown_sec: float = 300.0,
        max_attempts_per_hour: int = 60,
        monotonic_fn: Callable[[], float] = time.monotonic,
        rng_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.enabled = bool(enabled)
        self.inter_gpu_delay_sec = max(0.0, float(inter_gpu_delay_sec))
        self.adaptive_backoff = bool(adaptive_backoff)
        self.max_backoff_sec = max(0.0, float(max_backoff_sec))
        self.gpu_cooldown_sec = max(0.0, float(gpu_cooldown_sec))
        self.max_attempts_per_hour = max(0, int(max_attempts_per_hour))
        self._monotonic_fn = monotonic_fn
        self._rng_fn = rng_fn

        self._attempt_times: deque[float] = deque()
        self._gpu_cooldowns: dict[str, float] = {}
        self._consecutive_failed_rounds: int = 0
        self._round_backoff_until: float = 0.0

    def _now(self, now: float | None = None) -> float:
        return float(self._monotonic_fn() if now is None else now)

    def prune_expired(self, now: float | None = None) -> None:
        """Evict timestamps outside the 3600s window and expired GPU cooldown keys."""
        t = self._now(now)
        cutoff = t - _HOUR_WINDOW_SEC
        while self._attempt_times and self._attempt_times[0] <= cutoff:
            self._attempt_times.popleft()

        expired_gpus = [gpu for gpu, until in self._gpu_cooldowns.items() if until <= t]
        for gpu in expired_gpus:
            del self._gpu_cooldowns[gpu]

        if self._round_backoff_until <= t:
            self._round_backoff_until = 0.0

    def attempts_last_hour(self, now: float | None = None) -> int:
        """Return count of allocation attempts within the trailing 3600s window."""
        t = self._now(now)
        self.prune_expired(t)
        return len(self._attempt_times)

    def active_cooldowns(self, now: float | None = None) -> dict[str, float]:
        """Return active per-GPU cooldown remaining seconds mapped by uppercase GPU key."""
        t = self._now(now)
        self.prune_expired(t)
        if not self.enabled:
            return {}
        return {
            gpu: max(0.0, until - t)
            for gpu, until in self._gpu_cooldowns.items()
            if until > t
        }

    def is_gpu_cooled_down(self, gpu: str, now: float | None = None) -> tuple[bool, float]:
        """Return `(True, remaining_sec)` if `gpu` is currently in cooldown, else `(False, 0.0)`."""
        t = self._now(now)
        self.prune_expired(t)
        if not self.enabled:
            return False, 0.0
        gpu_u = gpu.strip().upper() if isinstance(gpu, str) else ""
        if not gpu_u:
            return False, 0.0
        until = self._gpu_cooldowns.get(gpu_u)
        if until is None or until <= t:
            return False, 0.0
        return True, max(0.0, until - t)

    def filter_ready_gpus(
        self, candidates: Iterable[str], now: float | None = None
    ) -> tuple[list[str], list[tuple[str, float]]]:
        """Split `candidates` into `(ready_gpus, [(cooled_gpu, remaining_sec), ...])`."""
        t = self._now(now)
        self.prune_expired(t)
        ready: list[str] = []
        cooled: list[tuple[str, float]] = []
        for gpu in candidates:
            is_cooled, remaining = self.is_gpu_cooled_down(gpu, now=t)
            if is_cooled:
                cooled.append((gpu, remaining))
            else:
                ready.append(gpu)
        return ready, cooled

    def earliest_cooldown_wait(
        self, candidates: Iterable[str], now: float | None = None
    ) -> float:
        """Return 0.0 if any candidate is ready or list is empty; else min remaining cooldown."""
        t = self._now(now)
        ready, cooled = self.filter_ready_gpus(candidates, now=t)
        if ready or not cooled:
            return 0.0
        return min(remaining for _, remaining in cooled)

    def check_budget(self, now: float | None = None) -> PacerDecision:
        """Check whether another allocation attempt is currently permitted."""
        t = self._now(now)
        self.prune_expired(t)
        if not self.enabled:
            return PacerDecision(allow=True, wait_seconds=0.0, reason="disabled", abort_round=False)

        backoff_wait = max(0.0, self._round_backoff_until - t)
        hourly_wait = 0.0
        if self.max_attempts_per_hour > 0 and len(self._attempt_times) >= self.max_attempts_per_hour:
            oldest = self._attempt_times[0]
            hourly_wait = max(0.0, (oldest + _HOUR_WINDOW_SEC) - t)

        if backoff_wait > 0.0 and backoff_wait >= hourly_wait:
            return PacerDecision(
                allow=False,
                wait_seconds=backoff_wait,
                reason=f"风控退避冷却中，还需等待 {backoff_wait:.1f}s",
                abort_round=True,
            )
        if hourly_wait > 0.0:
            return PacerDecision(
                allow=False,
                wait_seconds=hourly_wait,
                reason=(
                    f"已达到每小时尝试上限 ({len(self._attempt_times)}/{self.max_attempts_per_hour})，"
                    f"需等待 {hourly_wait:.1f}s"
                ),
                abort_round=True,
            )
        return PacerDecision(allow=True, wait_seconds=0.0, reason="ok", abort_round=False)

    def record_attempt(self, gpu: str, now: float | None = None) -> None:
        """Record an allocation attempt timestamp while keeping the 3600s deque bounded."""
        _ = gpu
        t = self._now(now)
        self.prune_expired(t)
        self._attempt_times.append(t)

    def next_inter_gpu_delay(self) -> float:
        """Return randomized inter-GPU jitter delay when enabled and configured."""
        if not self.enabled or self.inter_gpu_delay_sec <= 0.0:
            return 0.0
        factor = float(self._rng_fn(0.6, 1.4))
        return max(0.0, self.inter_gpu_delay_sec * factor)

    def record_failure(
        self,
        gpu: str,
        detail: str,
        *,
        now: float | None = None,
        base_interval: float = 30.0,
    ) -> tuple[str, bool, str]:
        """Classify failure, update backoff/cooldown state, and return `(kind, abort_round, hint)`."""
        t = self._now(now)
        self.prune_expired(t)
        kind = classify_assign_error(detail)
        gpu_u = gpu.strip().upper() if isinstance(gpu, str) else ""
        base = max(0.0, float(base_interval))

        if not self.enabled:
            return kind, False, f"分配失败 ({kind})"

        if kind == "rate_limit":
            self._consecutive_failed_rounds += 2
            streak = self._consecutive_failed_rounds
            if self.max_backoff_sec > 0.0:
                backoff = min(
                    self.max_backoff_sec,
                    max(base * 2.0, 60.0) * (2 ** min(4, streak)),
                )
                self._round_backoff_until = max(self._round_backoff_until, t + backoff)
            return (
                kind,
                True,
                "触发限流/风控保护（429/配额限制/验证码），立即中止本轮并进入退避避险",
            )

        if kind == "auth":
            if self.max_backoff_sec > 0.0:
                backoff = min(self.max_backoff_sec, max(base * 2.0, 120.0))
                self._round_backoff_until = max(self._round_backoff_until, t + backoff)
            return (
                kind,
                True,
                "检测到认证失效或未登录，本轮中止并延后重试，请重新完成 OAuth 登录",
            )

        if kind == "notebook_conflict":
            if self.max_backoff_sec > 0.0:
                backoff = min(self.max_backoff_sec, max(base, 60.0))
                self._round_backoff_until = max(self._round_backoff_until, t + backoff)
            return (
                kind,
                True,
                "目标笔记本已绑定运行中或活跃会话，本轮中止并延后重试",
            )

        if kind == "not_entitled":
            if self.gpu_cooldown_sec > 0.0 and gpu_u:
                cooldown = max(self.gpu_cooldown_sec, 1800.0)
                self._gpu_cooldowns[gpu_u] = max(
                    self._gpu_cooldowns.get(gpu_u, 0.0), t + cooldown
                )
                note = f"当前账号暂不具备 {gpu_u} 资格或配额，已加入长冷却并跳过"
            else:
                note = f"当前账号暂不具备 {gpu_u or '该型号'} 资格或配额，已禁用单型号冷却（跳过冷却）"
            return kind, False, note

        if kind == "too_many_sessions":
            if self.gpu_cooldown_sec > 0.0 and gpu_u:
                self._gpu_cooldowns[gpu_u] = max(
                    self._gpu_cooldowns.get(gpu_u, 0.0), t + self.gpu_cooldown_sec
                )
                note = f"活跃会话数受限或 {gpu_u} 返回 412，已将其加入冷却并尝试下一型号"
            else:
                note = f"活跃会话数受限或 {gpu_u or '该型号'} 返回 412，已禁用单型号冷却（跳过冷却）"
            return kind, False, note

        if kind == "capacity":
            return (
                kind,
                False,
                f"{gpu_u or '目标型号'} 暂缺可用算力或服务端临时不可用，继续尝试下一型号",
            )

        return kind, False, f"分配 {gpu_u or '目标型号'} 未成功，继续尝试下一型号"

    def record_success(self) -> None:
        """Reset consecutive round failure streak and round-level backoff upon success."""
        self._consecutive_failed_rounds = 0
        self._round_backoff_until = 0.0

    def reset_window_streak(self) -> None:
        """Reset transient round failure streak when entering a new scheduled window.

        Preserves trailing hourly attempt timestamps (`_attempt_times`) and active
        per-GPU cooldowns (e.g., long 400 `not_entitled` cooldowns).
        """
        self._consecutive_failed_rounds = 0
        self._round_backoff_until = 0.0

    def on_round_complete(
        self,
        had_success: bool,
        base_interval: float,
        *,
        had_rate_limit: bool = False,
        all_cooled_or_412: bool = False,
        now: float | None = None,
    ) -> float:
        """Compute next round sleep interval and update consecutive-failure backoff state."""
        base = max(0.0, float(base_interval))
        t = self._now(now)
        self.prune_expired(t)

        if had_success:
            self.record_success()
            return base

        if not self.enabled:
            return base

        if had_rate_limit:
            if self._consecutive_failed_rounds < 2:
                self._consecutive_failed_rounds += 2
        elif not all_cooled_or_412:
            self._consecutive_failed_rounds += 1

        exp_wait = 0.0
        streak = self._consecutive_failed_rounds
        if self.adaptive_backoff and streak >= 2 and self.max_backoff_sec > 0.0:
            exp_wait = min(
                self.max_backoff_sec,
                base * (1.5 ** min(6, streak - 1)),
            )

        backoff_wait = max(0.0, self._round_backoff_until - t)
        return max(base, exp_wait, backoff_wait)

    def status_summary(self, now: float | None = None) -> dict[str, object]:
        """Return a snapshot dict of pacer counters, active cooldowns, and backoff remaining."""
        t = self._now(now)
        self.prune_expired(t)
        return {
            "enabled": self.enabled,
            "attempts_last_hour": len(self._attempt_times),
            "max_attempts_per_hour": self.max_attempts_per_hour,
            "cooldowns": self.active_cooldowns(t),
            "consecutive_failed_rounds": self._consecutive_failed_rounds,
            "backoff_remaining_sec": (
                max(0.0, self._round_backoff_until - t) if self.enabled else 0.0
            ),
        }


def _kill_process_tree(pid: int, proc: subprocess.Popen[str]) -> None:
    """Best-effort termination of a subprocess and its descendant process tree."""
    if sys.platform == "win32" and pid > 0:
        taskkill_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "timeout": 5.0,
        }
        create_no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if create_no_window:
            taskkill_kwargs["creationflags"] = create_no_window
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], **taskkill_kwargs)
        except (OSError, subprocess.SubprocessError):
            pass

    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=3.0)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _drain_stream_tail(stream: Any, chunks: deque[str], limit: int) -> None:
    """Continuously drain a text stream while bounding buffered memory to `limit` chars."""
    if stream is None:
        return
    total = 0
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            if limit <= 0:
                continue
            chunks.append(chunk)
            total += len(chunk)
            while total > limit and len(chunks) > 1:
                removed = chunks.popleft()
                total -= len(removed)
            if total > limit and len(chunks) == 1:
                chunks[0] = chunks[0][-limit:]
                total = len(chunks[0])
    except (OSError, ValueError, RuntimeError):
        pass
    finally:
        try:
            stream.close()
        except (OSError, ValueError, RuntimeError):
            pass


def run_subprocess_managed(
    cmd: Any,
    *,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    input_text: str | None = None,
    creationflags: int = 0,
    max_output_chars: int = 200_000,
    stop_event: threading.Event | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command via Popen with bounded output tail, stop_event abort, and tree kill."""
    if stop_event is not None and stop_event.is_set():
        return subprocess.CompletedProcess(cmd, -1, "", "")

    limit = max(0, int(max_output_chars))
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if env is not None:
        popen_kwargs["env"] = dict(env)
    if creationflags:
        popen_kwargs["creationflags"] = int(creationflags)

    proc = subprocess.Popen(cmd, **popen_kwargs)
    stdout_chunks: deque[str] = deque()
    stderr_chunks: deque[str] = deque()

    out_thread = threading.Thread(
        target=_drain_stream_tail, args=(proc.stdout, stdout_chunks, limit), daemon=True
    )
    err_thread = threading.Thread(
        target=_drain_stream_tail, args=(proc.stderr, stderr_chunks, limit), daemon=True
    )
    out_thread.start()
    err_thread.start()

    in_thread: threading.Thread | None = None
    if input_text is not None and proc.stdin is not None:
        def _write_stdin() -> None:
            stdin_pipe = proc.stdin
            if stdin_pipe is None:
                return
            try:
                if input_text:
                    stdin_pipe.write(input_text)
                stdin_pipe.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                try:
                    stdin_pipe.close()
                except (OSError, ValueError, RuntimeError):
                    pass

        in_thread = threading.Thread(target=_write_stdin, daemon=True)
        in_thread.start()

    deadline = (time.monotonic() + max(0.0, float(timeout))) if timeout is not None else None
    poll_step = 0.1
    timed_out = False
    stopped = False

    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                stopped = True
                break

            remaining: float | None = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    timed_out = True
                    break

            if stop_event is not None:
                wait_slice = min(poll_step, remaining) if remaining is not None else poll_step
            else:
                wait_slice = remaining

            try:
                proc.wait(timeout=wait_slice)
                break
            except subprocess.TimeoutExpired:
                if stop_event is None and deadline is not None:
                    timed_out = True
                    break
                continue

        if timed_out or stopped:
            _kill_process_tree(proc.pid, proc)
    except BaseException:
        if proc.poll() is None:
            _kill_process_tree(proc.pid, proc)
        raise
    finally:
        if proc.poll() is None:
            _kill_process_tree(proc.pid, proc)
        out_thread.join(timeout=1.5)
        err_thread.join(timeout=1.5)
        if in_thread is not None:
            in_thread.join(timeout=0.5)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError, RuntimeError):
                    pass

    out_text = "".join(stdout_chunks)[-limit:] if limit > 0 else ""
    err_text = "".join(stderr_chunks)[-limit:] if limit > 0 else ""

    if timed_out:
        assert timeout is not None
        raise subprocess.TimeoutExpired(cmd, timeout, output=out_text, stderr=err_text)

    rc = proc.returncode if proc.returncode is not None else -1
    return subprocess.CompletedProcess(cmd, rc, out_text, err_text)
