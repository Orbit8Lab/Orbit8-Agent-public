"""Background execution of job steps.

Why there is no queue broker here: the artifact tree already *is* the
job state. A worker that dies mid-job leaves the artifacts it wrote, and
the next `next_step()` re-derives where to resume. That is the whole
point of deriving state instead of storing it (design §3.2), and it
means a thread plus a lock is sufficient for the beta. Redis earns its
place when work must span machines, not before.

What the runner adds on top of `Job.next_step()` is only this: a loop
that stops at gates, and an in-memory view of what a job is doing right
now, so the UI can distinguish "working" from "stuck on a gate" from
"crashed".
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Optional

from ..controller import Job
from ..llm import build_provider
from ..progress import Progress, bind, observe, unbind

#: Longest error the job page shows (issue #22: an 80-error validation
#: message was ~16 KB and flooded the page).
MAX_ERROR_CHARS = 2000

log = logging.getLogger(__name__)

# A job advances until it hits a gate; this only bounds a pathological
# loop where a stage reports progress without ever reaching one.
MAX_STEPS_PER_RUN = int(os.environ.get("ORBIT8_MAX_STEPS", "40"))


@dataclass
class RunState:
    """What a job is doing *now*. Deliberately not persisted: the durable
    truth is the artifact tree, and a stale 'running' row surviving a
    restart would be a lie the UI repeats."""
    status: str = "idle"          # idle | running | waiting_gate | error
    error: Optional[str] = None
    progress: dict = field(default_factory=dict)
    #: When this run began, when its current step began (ISO 8601 UTC),
    #: and how many steps it has finished — so the UI can say "step 3,
    #: 4 min in" instead of an unexplained spinner.
    started_at: Optional[str] = None
    step_started_at: Optional[str] = None
    steps_done: int = 0


class JobRunner:
    """Runs `next_step()` in a background thread, one run per job."""

    def __init__(self, jobs_root: Path,
                 provider_factory: Optional[Callable] = None,
                 dry_run: bool = False):
        self.root = Path(jobs_root)
        #: job_id -> the jobs root holding it, when jobs live in one root
        #: per organization (tenant_roots.py, #154). Unset: `self.root`.
        self.locate: Optional[Callable[[str], Optional[Path]]] = None
        self.dry_run = dry_run
        self._factory = provider_factory
        self._states: Dict[str, RunState] = {}
        self._threads: Dict[str, threading.Thread] = {}
        # Live progress of the run in each job's thread (#89).
        self._live: Dict[str, Progress] = {}
        self._lock = threading.Lock()
        #: on_finished(job_id, event): told when a background task or a
        #: pipeline run ends, so the job's chat can report it. Never
        #: allowed to break the run.
        self.on_finished: Optional[Callable[[str, dict], None]] = None

    # ------------------------------------------------------------ public

    def state(self, job_id: str) -> RunState:
        with self._lock:
            state = self._states.get(job_id, RunState())
            live = self._live.get(job_id)
        if live is None or state.status != "running":
            return state
        # A copy: the stored state must not accumulate snapshots.
        return RunState(status=state.status, error=state.error,
                        progress={**(state.progress or {}),
                                  "live": live.snapshot()},
                        started_at=state.started_at,
                        step_started_at=state.step_started_at,
                        steps_done=state.steps_done)

    def start(self, job_id: str) -> RunState:
        """Begin advancing a job. Idempotent: a second call while the job
        is already running is a no-op, so a UI that polls and retries
        cannot start two workers on one artifact tree."""
        with self._lock:
            current = self._states.get(job_id)
            if current and current.status == "running":
                return current
            state = RunState(status="running", started_at=_now(),
                             step_started_at=_now())
            self._states[job_id] = state
            thread = threading.Thread(target=self._run, args=(job_id,),
                                      name=f"orbit8-job-{job_id}",
                                      daemon=True)
            self._threads[job_id] = thread
        thread.start()
        return state

    def start_task(self, job_id: str, label: str,
                   task: Callable[[Callable], dict]) -> RunState:
        """Run a one-off job action in the background (#80: LQA again),
        sharing the job's run slot so it never overlaps the pipeline.

        `task(factory)` receives the locale -> provider factory (None in
        dry-run) and returns a summary, shown as the run's progress. A job
        already running refuses with ValueError."""
        with self._lock:
            current = self._states.get(job_id)
            if current and current.status == "running":
                raise ValueError("the job is running; wait for it to stop")
            state = RunState(status="running", started_at=_now(),
                             step_started_at=_now(),
                             progress={"phase": "TASK", "action": label})
            self._states[job_id] = state

            def run() -> None:
                live = Progress(job_id, label)
                with self._lock:
                    self._live[job_id] = live
                token = bind(live)
                event = {"kind": "task", "label": label,
                         "started_at": state.started_at}
                try:
                    with self._recording(job_id, label):
                        result = task(self._provider_factory())
                    self._set(job_id, status="idle",
                              progress={"phase": "TASK", "action": label,
                                        "result": result})
                    event.update(status="done", result=result)
                except Exception as err:              # noqa: BLE001
                    log.exception("job %s task %s failed", job_id, label)
                    message = f"{type(err).__name__}: {err}"
                    self._set(job_id, status="error",
                              error=message[:MAX_ERROR_CHARS])
                    event.update(status="error",
                                 error=message[:MAX_ERROR_CHARS])
                finally:
                    unbind(token)
                    with self._lock:
                        self._live.pop(job_id, None)
                self._finished(job_id, event)

            thread = threading.Thread(target=run, daemon=True,
                                      name=f"orbit8-task-{job_id}")
            self._threads[job_id] = thread
        thread.start()
        return state

    def join(self, job_id: str, timeout: Optional[float] = None) -> None:
        """Block until a job's run finishes. For tests and shutdown."""
        with self._lock:
            thread = self._threads.get(job_id)
        if thread:
            thread.join(timeout)

    # ----------------------------------------------------------- private

    def _provider_factory(self):
        """Every provider a run builds is observed (#89): each AI call is
        timed, counted in the run's progress and logged."""
        if self._factory is not None:
            factory = self._factory
            return lambda locale: observe(factory(locale))
        if self.dry_run:
            return None
        provider = os.environ.get("ORBIT8_PROVIDER", "deepseek")
        model = os.environ.get("ORBIT8_MODEL") or None
        # Built per call rather than cached: a locale-specific factory is
        # what the controller expects, and a shared client across threads
        # is a harder thing to reason about than a cheap constructor.
        return lambda locale: observe(build_provider(provider, model=model))

    def _run(self, job_id: str) -> None:
        """Advance the job until a gate, completion, or failure."""
        live = Progress(job_id, "pipeline")
        with self._lock:
            self._live[job_id] = live
        token = bind(live)
        try:
            self._advance(job_id, live)
        finally:
            unbind(token)
            with self._lock:
                self._live.pop(job_id, None)
        state = self.state(job_id)
        if state.steps_done or state.status == "error":
            # A run that only found the job already at a gate is not news.
            self._finished(job_id, {
                "kind": "pipeline", "status": state.status,
                "error": state.error, "steps": state.steps_done,
                "started_at": state.started_at, **(state.progress or {})})

    def root_of(self, job_id: str) -> Path:
        """The jobs root holding `job_id`."""
        found = self.locate(job_id) if self.locate else None
        return found or self.root

    def _recording(self, job_id: str, label: str):
        """A task is a step of the job's timeline too (#72): it takes the
        stage its outputs belong to, else the stage the job is at."""
        from ..timeline import recording
        job = Job(self.root_of(job_id), job_id)
        try:
            phase = job.derive().phase
        except Exception:                             # noqa: BLE001
            phase = None
        return recording(job, phase=None, action=label, kind="task",
                         fallback_phase=phase)

    def _finished(self, job_id: str, event: dict) -> None:
        if self.on_finished is None:
            return
        try:
            self.on_finished(job_id, event)
        except Exception:                                 # noqa: BLE001
            log.exception("job %s: run report failed", job_id)

    def _advance(self, job_id: str, live: Progress) -> None:
        try:
            job = Job(self.root_of(job_id), job_id)
            factory = self._provider_factory()
            for step in range(MAX_STEPS_PER_RUN):
                stage = job.derive()
                if stage.gate:
                    self._set(job_id, status="waiting_gate",
                              progress={"phase": stage.phase,
                                        "action": stage.action,
                                        "gate": stage.gate},
                              steps_done=step)
                    return
                self._set(job_id, status="running",
                          progress={"phase": stage.phase,
                                    "action": stage.action,
                                    "target": stage.target},
                          step_started_at=_now(), steps_done=step)
                before = (stage.phase, stage.action, stage.target)
                live.phase(f"{stage.phase.title()}: {stage.action}"
                           + (f" · {stage.target}" if stage.target else ""))
                job.next_step(factory, dry_run=self.dry_run)
                after = job.derive()
                if (after.phase, after.action, after.target) == before:
                    # The step ran but the derivation did not move. Either
                    # the job is complete or a stage is not producing its
                    # declared artifact; either way, looping would spin.
                    self._set(job_id, status="idle",
                              progress={"phase": after.phase,
                                        "action": after.action},
                              steps_done=step + 1)
                    return
            self._set(job_id, status="idle",
                      progress={"detail": f"stopped after {MAX_STEPS_PER_RUN} steps"})
        except Exception as err:                      # noqa: BLE001
            # A crashed job must be visible, not silent. The artifacts
            # written so far survive, so /jobs/{id}/run resumes.
            log.exception("job %s failed", job_id)
            message = f"{type(err).__name__}: {err}"
            # Cap what the job page shows; the full text is in the log.
            if len(message) > MAX_ERROR_CHARS:
                log.error("job %s failed: %s", job_id, message)
                message = (message[:MAX_ERROR_CHARS]
                           + f"… [{len(message) - MAX_ERROR_CHARS:,} more "
                             f"characters in the server log]")
            self._set(job_id, status="error", error=message)

    def _set(self, job_id: str, *, status: str, error: Optional[str] = None,
             progress: Optional[dict] = None,
             step_started_at: Optional[str] = None,
             steps_done: Optional[int] = None) -> None:
        with self._lock:
            prev = self._states.get(job_id, RunState())
            self._states[job_id] = RunState(
                status=status, error=error, progress=progress or {},
                started_at=prev.started_at,
                step_started_at=step_started_at or prev.step_started_at,
                steps_done=(prev.steps_done if steps_done is None
                            else steps_done))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
