"""One loop for AI-written sandbox tasks (#100, epic #99): write a
script → run it → check the result → deliver, or retry with the failed
checks as feedback.

Intake (#98) was the first user. What differs between tasks is only:
the prompt, how a script is run and its output parsed, and the check
that tells a right result from a wrong one. So a `Task` supplies those
three, and `run_task` owns the rest: the attempt budget, fence
stripping, the retry message, revising a stored script, and the record
of what was tried.

Rules every task keeps:
- scripts run in the sandbox with `packages=True`: the vetted parsers,
  the `orbit8_read` helpers, and the file guard (reads only inside the
  sandbox folder and the Python install; writes only in the folder; no
  network or processes);
- only output that passes the task's check is delivered; otherwise
  `TaskFailed` carries what is still wrong;
- a task never changes a job. Changes go through the action registry,
  with the operator's confirmation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional, Protocol, Tuple

from .codegen import _strip_fences
from . import prompts
from .llm import Provider, model_fingerprint

MAX_ATTEMPTS = 3


class Report(Protocol):
    """What a check returns (intake_checks.CheckReport satisfies it)."""
    @property
    def passed(self) -> bool: ...
    def feedback(self) -> str: ...


@dataclass
class Task:
    #: short name for records and errors, e.g. "intake", "report"
    kind: str
    system: str
    #: (previous script or None, its feedback or None) -> the user prompt
    prompt: Callable[[Optional[str], Optional[str]], str]
    #: script -> (output, report). Raise ValueError when the script does
    #: not run or its output has the wrong shape; the message is fed back.
    attempt: Callable[[str], Tuple[Any, Report]]
    max_attempts: int = MAX_ATTEMPTS
    max_tokens: int = 3000


@dataclass
class TaskResult:
    script: str
    output: Any
    report: Report
    attempts: int
    fingerprint: str
    prompts: List[str] = field(default_factory=list)


class TaskFailed(RuntimeError):
    """No script passed within the budget. The message says what is
    still wrong (the last feedback)."""

    def __init__(self, message: str, *, feedback: str = "",
                 prompts: Optional[List[str]] = None):
        super().__init__(message)
        self.feedback = feedback
        self.prompts = prompts or []


def _try(task: Task, script: str) -> Tuple[Any, Optional[Report], str]:
    try:
        output, report = task.attempt(script)
    except ValueError as err:
        return None, None, f"- runs: {err}"
    return output, report, ("" if report.passed else report.feedback())


def run_task(provider: Provider, task: Task, *,
             start_from: Optional[str] = None,
             correction: Optional[str] = None) -> TaskResult:
    """The loop. `start_from` is a stored script: when it no longer
    passes, the model revises it instead of starting over (and when it
    still passes, it is returned without a model call). `correction` is
    what a person says is wrong with `start_from`'s output: the script is
    revised even though it passes the checks (#64)."""
    previous, feedback = None, None
    if start_from and correction:
        previous = start_from
        feedback = prompts.text("task_loop.correction",
                                correction=correction.strip())
    elif start_from:
        output, report, problem = _try(task, start_from)
        if report is not None and report.passed:
            return TaskResult(start_from, output, report, 0,
                              "stored", [])
        previous, feedback = start_from, problem
    fingerprint = model_fingerprint(provider, task.system)
    prompts: List[str] = []
    for attempt in range(1, task.max_attempts + 1):
        prompt = task.prompt(previous, feedback)
        prompts.append(prompt)
        script = _strip_fences(provider.complete(
            task.system, prompt, temperature=0.0, max_tokens=task.max_tokens))
        output, report, problem = _try(task, script)
        if report is not None and report.passed:
            return TaskResult(script, output, report, attempt, fingerprint,
                              prompts)
        previous, feedback = script, problem
    raise TaskFailed(
        f"{task.kind}: no script passed the checks in {task.max_attempts} "
        f"attempts. Still wrong:\n{feedback}", feedback=feedback or "",
        prompts=prompts)


# -------------------------------------------------- running against a job

def run_job_script(script: str, job, *, extra_files=(), locales=None,
                   timeout: float = 30.0):
    """Run a task script against a read-only snapshot of `job`
    (sys.argv[1] is the snapshot; extra files follow). The job folder is
    never handed over, and the sandbox's file guard refuses any path
    outside the sandbox's own folder."""
    import tempfile
    from pathlib import Path

    from .intake_helpers import HELPERS
    from .job_data import write_snapshot
    from .sandbox import run_sandboxed
    with tempfile.TemporaryDirectory(prefix="orbit8-job-") as tmp:
        snap = write_snapshot(job, Path(tmp), locales=locales)
        return run_sandboxed(script, [snap, *extra_files], timeout=timeout,
                             packages=True, helpers=HELPERS)
