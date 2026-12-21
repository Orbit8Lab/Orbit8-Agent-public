"""Live progress for AI work (#89): which step, k of N, time per call.

AI steps ran for minutes showing only "Running…". On one live job, an LQA
re-run sat on that label for 25 minutes and nobody, not even someone
reading `fly logs`, could tell which step it was on or whether it was
stuck. This module is the one place a long-running step reports to.

Two levels, because a run has steps and a step has batches:

    phase     "LQA review" (2 of 3)          set by whoever plans the run
    activity  "AI review" 31 of 61 batches   set by the loop doing the work

Deep code reports without callbacks being threaded through every call:
the runner binds a `Progress` to the job's thread (`bind`), and loops use
`current()`, which is a no-op when nothing is bound (CLI, tests). Every
AI call is timed by `ObservedProvider`, which also writes one log line
per call (no content), so "how far is it?" is answerable from the logs.
"""
from __future__ import annotations

import contextvars
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

log = logging.getLogger("orbit8.ai")

#: No AI call finished and nothing advanced for this long: say it may be
#: stuck. One reasoning-model call can legitimately take a minute or two.
STALL_SECONDS = 180


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Progress:
    def __init__(self, job_id: str = "", label: str = ""):
        self.job_id = job_id
        self.label = label
        self._lock = threading.Lock()
        self._phases: List[str] = []
        self._phase: Optional[str] = None
        self._phase_index: Optional[int] = None
        self._activity: Optional[str] = None
        self._unit = "batches"
        self._done = 0
        self._failed = 0
        self._total: Optional[int] = None
        self._activity_started = time.monotonic()
        self._activity_started_at = _now()
        self._calls = 0
        self._call_failures = 0
        self._call_seconds = 0.0
        self._call_tokens = 0.0
        self._last_call_at: Optional[str] = None
        self._last_change = time.monotonic()
        self._in_call_since: Optional[float] = None
        self.started_at = _now()

    # -- planning ----------------------------------------------------

    def plan(self, phases: List[str]) -> None:
        """The run's steps, in order ("Re-classify", "LQA review", …)."""
        with self._lock:
            self._phases = list(phases)

    def phase(self, name: str) -> None:
        with self._lock:
            self._phase = name
            self._phase_index = (self._phases.index(name) + 1
                                 if name in self._phases else None)
            self._activity = None
            self._total = None
            self._done = self._failed = 0
            self._touch()

    def activity(self, name: str, total: Optional[int] = None,
                 unit: str = "batches") -> None:
        """Start counting a loop: `total` items of `unit`."""
        with self._lock:
            self._activity = name
            self._total = total
            self._unit = unit
            self._done = self._failed = 0
            self._activity_started = time.monotonic()
            self._activity_started_at = _now()
            self._touch()

    def tick(self, n: int = 1, *, failed: bool = False) -> None:
        with self._lock:
            self._done += n
            if failed:
                self._failed += n
            self._touch()

    # -- AI calls (ObservedProvider) ----------------------------------

    def call_started(self) -> None:
        with self._lock:
            self._in_call_since = time.monotonic()

    def call_finished(self, seconds: float, ok: bool,
                      tokens: float = 0.0) -> None:
        with self._lock:
            self._calls += 1
            self._call_seconds += seconds
            self._call_tokens += tokens or 0.0
            if not ok:
                self._call_failures += 1
            self._last_call_at = _now()
            self._in_call_since = None
            self._touch()

    def usage(self) -> Optional[Dict[str, float]]:
        """AI calls and tokens so far; None when nothing is counted (the
        timeline logs each step's difference, #72)."""
        with self._lock:
            return {"calls": self._calls, "tokens": self._call_tokens}

    def _touch(self) -> None:
        self._last_change = time.monotonic()

    # -- reading -----------------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._activity_started
            eta = None
            if self._total and self._done and self._done < self._total:
                eta = round(elapsed / self._done * (self._total - self._done))
            idle = now - self._last_change
            return {
                "label": self.label,
                "phase": self._phase, "phase_index": self._phase_index,
                "phases": len(self._phases) or None,
                "activity": self._activity, "unit": self._unit,
                "done": self._done, "total": self._total,
                "failed": self._failed,
                "activity_started_at": self._activity_started_at,
                "eta_seconds": eta,
                "calls": self._calls, "call_failures": self._call_failures,
                "avg_call_seconds": (round(self._call_seconds / self._calls, 1)
                                     if self._calls else None),
                "last_call_at": self._last_call_at,
                "waiting_on_ai_seconds": (round(now - self._in_call_since)
                                          if self._in_call_since else None),
                "idle_seconds": round(idle),
                "stalled": idle > STALL_SECONDS,
                "started_at": self.started_at,
            }

    def describe(self) -> str:
        """One line for logs: 'LQA review 2/3 · AI review 31/61'."""
        s = self.snapshot()
        parts = []
        if s["phase"]:
            parts.append(s["phase"] + (f" {s['phase_index']}/{s['phases']}"
                                       if s["phase_index"] else ""))
        if s["activity"]:
            parts.append(s["activity"] + (f" {s['done']}/{s['total']}"
                                          if s["total"] else ""))
        return " · ".join(parts) or self.label or "-"


class _NoProgress(Progress):
    """What `current()` returns when nothing is bound: accepts everything,
    keeps nothing observable."""

    def usage(self) -> None:
        return None


_current: contextvars.ContextVar[Optional[Progress]] = contextvars.ContextVar(
    "orbit8_progress", default=None)


def current() -> Progress:
    p = _current.get()
    return p if p is not None else _NoProgress()


def bind(progress: Progress):
    return _current.set(progress)


def unbind(token) -> None:
    _current.reset(token)


class ObservedProvider:
    """Wraps a provider: times every call, counts it in the bound
    `Progress`, and logs one line per call (job, step, model, seconds,
    tokens; never the prompt or the answer). Everything else is passed
    through, so callers see the same `name`, `model`, `tokens_spent`."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def complete(self, system: str, user: str, **kwargs):
        p = current()
        before = getattr(self._inner, "tokens_spent", 0.0) or 0.0
        p.call_started()
        started = time.monotonic()
        ok = False
        try:
            result = self._inner.complete(system, user, **kwargs)
            ok = True
            return result
        finally:
            seconds = time.monotonic() - started
            tokens = (getattr(self._inner, "tokens_spent", 0.0) or 0.0) - before
            p.call_finished(seconds, ok, tokens)
            if not isinstance(p, _NoProgress):
                log.info("ai call job=%s step=%s model=%s/%s %.1fs tokens=%d %s",
                         p.job_id, p.describe(),
                         getattr(self._inner, "name", "?"),
                         getattr(self._inner, "model", "?"),
                         seconds, tokens, "ok" if ok else "FAILED")


def observe(provider):
    """Wrap once; None and already-wrapped providers pass through."""
    if provider is None or isinstance(provider, ObservedProvider):
        return provider
    return ObservedProvider(provider)
