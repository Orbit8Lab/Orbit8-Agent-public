"""#100 part 2: one loop for AI-written sandbox tasks with a swappable
check, a read-only job snapshot, and a sandbox that only reads."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from orbit8 import job_data
from orbit8.controller import Job
from orbit8.intake_helpers import HELPERS
from orbit8.sandbox import run_sandboxed
from orbit8.schemas import IntakeBrief
from orbit8.task_loop import Task, TaskFailed, run_job_script, run_task

from test_pe_write_back import SOURCE, _walk


class Scripted:
    name, model = "scripted", "v1"

    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    def complete(self, system, user, **_kw):
        self.prompts.append(user)
        return self.answers.pop(0)


@dataclass
class Verdict:
    passed: bool
    why: str = ""

    def feedback(self) -> str:
        return self.why


def _numbers_task(want: int, **kw) -> Task:
    """A toy task: the script prints a number; the check wants `want`."""
    def attempt(script):
        r = run_sandboxed(script, [Path(__file__)], packages=True,
                          helpers=HELPERS)
        if not r.ok:
            raise ValueError(r.stderr.strip().splitlines()[-1])
        got = int(r.stdout)
        return got, Verdict(got == want, f"- total: printed {got}, the "
                                         f"recomputed total is {want}")

    def prompt(previous, feedback):
        return f"PREVIOUS:\n{previous}\nFEEDBACK:\n{feedback}" if previous else "go"

    return Task(kind="toy", system="sys", prompt=prompt, attempt=attempt, **kw)


# ------------------------------------------------------------ the loop

def test_the_check_is_swappable_and_its_feedback_drives_the_retry():
    model = Scripted("print(41)", "```python\nprint(42)\n```")
    done = run_task(model, _numbers_task(42))
    assert (done.output, done.attempts) == (42, 2)
    assert "printed 41, the recomputed total is 42" in model.prompts[1]


def test_a_crash_is_feedback_and_the_budget_ends_in_task_failed():
    model = Scripted("import requests", "print(1)")
    with pytest.raises(TaskFailed) as err:
        run_task(model, _numbers_task(42, max_attempts=2))
    assert "requests is not allowed" in model.prompts[1]
    assert "printed 1" in err.value.feedback


def test_a_stored_script_that_passes_costs_no_model_call():
    model = Scripted()
    done = run_task(model, _numbers_task(42), start_from="print(42)")
    assert done.attempts == 0 and model.prompts == []
    model = Scripted("print(42)")
    run_task(model, _numbers_task(42), start_from="print(7)")
    assert "PREVIOUS:\nprint(7)" in model.prompts[0]


# ------------------------------------------------------ the job snapshot

@pytest.fixture()
def job(tmp_path: Path) -> Job:
    src = tmp_path / "s.json"
    src.write_text(json.dumps(SOURCE, ensure_ascii=False), encoding="utf-8")
    j = Job.init(tmp_path / "jobs", "task-job", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["ko"]),
        source_files=[str(src)], pilot_size=2)
    _walk(j, "G3")
    return j


def test_snapshot_has_strings_types_translations_and_glossary(job):
    data = job_data.snapshot(job)
    assert data["version"] == 1 and data["source_lang"] == "zh"
    assert len(data["strings"]) == len(set(SOURCE.values()))
    first = data["strings"][0]
    assert {"uid", "keys", "text", "type", "context"} <= set(first)
    [ko] = data["translations"]["ko"][:1]
    assert ko["uid"] == first["uid"] and ko["target"]
    assert isinstance(data["glossary"]["ko"], list)
    json.dumps(data)                                    # plain data only


def test_a_job_script_reads_the_snapshot_and_cannot_reach_the_job(job):
    report = r"""
from collections import Counter
from orbit8_read import job_data, translations
data = job_data()
rows = translations(data, "ko")
print(dict(Counter(r["type"] for r in rows)), sum(1 for r in rows if r["target"]))
"""
    r = run_job_script(report, job)
    assert r.ok, r.stderr
    assert str(len(set(SOURCE.values()))) in r.stdout
    db = job.store.run_db_path("ko")
    for code in (f"open({str(db)!r}, 'rb').read()",
                 f"import sqlite3; sqlite3.connect({str(db)!r}).execute('select 1')",
                 f"import os; os.listdir({str(job.store.job_dir)!r})",
                 f"open({str(job.store.job_dir / 'x.txt')!r}, 'w')"):
        r = run_job_script(code, job)
        assert not r.ok and "not allowed" in r.stderr, code
    assert not (job.store.job_dir / "x.txt").exists()


# ------------------------------------------------- the sandbox file guard

def test_the_guard_keeps_reads_and_writes_inside_the_sandbox(tmp_path):
    outside = tmp_path / "other-job.txt"
    outside.write_text("secret")
    f = tmp_path / "in.txt"
    f.write_text("hi")
    ok = run_sandboxed("import sys, csv, tempfile, zipfile, unicodedata\n"
                       "open('scratch.txt', 'w').write(open(sys.argv[1]).read())\n"
                       "print(open('scratch.txt').read())", f, packages=True)
    assert ok.ok and ok.stdout.strip() == "hi", ok.stderr
    for code in (f"open({str(outside)!r}).read()",
                 f"open({str(outside)!r}, 'a').write('x')",
                 f"import os; os.remove({str(outside)!r})",
                 f"import os; os.rename({str(outside)!r}, 'stolen')",
                 "import pathlib; pathlib.Path('/etc/hosts').read_text()",
                 "import os; os.listdir('/')",
                 "import os; os.system('true')",
                 "import os; os.fork()",
                 "import _socket"):
        r = run_sandboxed(code, f, packages=True)
        assert not r.ok and "not allowed" in r.stderr, code
    assert outside.read_text() == "secret"
