"""#89: AI work reports step, k of N, timing and a stalled flag; every AI
call is logged (without content); a failed re-classification stops."""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

import pytest

from orbit8 import progress
from orbit8.progress import ObservedProvider, Progress, bind, current, unbind


class Scripted:
    name, model = "scripted", "m1"

    def __init__(self, answer="{}", fail=False, tokens=10.0):
        self.answer, self.fail, self.tokens_spent, self.step = (
            answer, fail, 0.0, tokens)

    def complete(self, system, user, **kw):
        self.tokens_spent += self.step
        if self.fail:
            raise RuntimeError("provider down")
        return self.answer


def test_snapshot_counts_phases_activities_and_eta():
    p = Progress("job-1", "LQA again")
    p.plan(["Re-classify", "LQA review", "Bug report"])
    p.phase("LQA review")
    p.activity("AI review", total=4)
    p.tick()
    p.tick(failed=True)
    s = p.snapshot()
    assert (s["phase"], s["phase_index"], s["phases"]) == ("LQA review", 2, 3)
    assert (s["activity"], s["done"], s["total"], s["failed"]) == (
        "AI review", 2, 4, 1)
    assert s["eta_seconds"] is not None and s["stalled"] is False
    assert p.describe() == "LQA review 2/3 · AI review 2/4"


def test_stalled_when_nothing_moves(monkeypatch):
    monkeypatch.setattr(progress, "STALL_SECONDS", -1)
    assert Progress().snapshot()["stalled"] is True


def test_current_is_a_harmless_no_op_when_unbound():
    current().activity("x", total=3)
    current().tick()                                  # no error, no state
    p = Progress("j")
    token = bind(p)
    try:
        current().activity("Translating", total=2)
        current().tick()
    finally:
        unbind(token)
    assert p.snapshot()["done"] == 1


def test_observed_provider_counts_and_logs_without_content(caplog):
    p = Progress("job-7", "pipeline")
    p.phase("Production: full translate loop · zh")
    token = bind(p)
    provider = ObservedProvider(Scripted(answer="SECRET ANSWER"))
    try:
        with caplog.at_level(logging.INFO, logger="orbit8.ai"):
            assert provider.complete("sys", "SECRET PROMPT") == "SECRET ANSWER"
            failing = ObservedProvider(Scripted(fail=True))
            with pytest.raises(RuntimeError):
                failing.complete("s", "u")
    finally:
        unbind(token)
    s = p.snapshot()
    assert (s["calls"], s["call_failures"]) == (2, 1)
    assert s["avg_call_seconds"] is not None and s["last_call_at"]
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2
    assert "job=job-7" in lines[0] and "scripted/m1" in lines[0]
    assert "tokens=10" in lines[0] and lines[1].endswith("FAILED")
    assert not any("SECRET" in line for line in lines)
    # attributes pass through, so fingerprints and token counts still work
    assert (provider.name, provider.model, provider.tokens_spent) == (
        "scripted", "m1", 10.0)
    assert progress.observe(provider) is provider and progress.observe(None) is None


def test_classification_reports_batches_and_failures():
    from orbit8.classify import classify_batch
    p = Progress("j")
    token = bind(p)
    try:
        classify_batch([(f"K{i}", f"text {i}", "") for i in range(90)],
                       provider=Scripted(fail=True), batch_size=40)
    finally:
        unbind(token)
    s = p.snapshot()
    assert (s["activity"], s["done"], s["total"], s["failed"]) == (
        "Classifying string types", 3, 3, 3)


def test_runner_shows_live_progress_while_a_task_runs(tmp_path):
    from orbit8.server.runner import JobRunner
    runner = JobRunner(tmp_path, dry_run=True)
    started, release = threading.Event(), threading.Event()

    def task(factory):
        live = current()
        live.plan(["LQA review", "Bug report"])
        live.phase("LQA review")
        live.activity("AI review", total=10)
        for _ in range(3):
            live.tick()
        started.set()
        release.wait(5)
        return {"ok": True}

    runner.start_task("job-x", "LQA again · zh", task)
    assert started.wait(5)
    live = runner.state("job-x").progress["live"]
    assert live["label"] == "LQA again · zh"
    assert (live["phase_index"], live["phases"], live["done"], live["total"]) == (
        1, 2, 3, 10)
    release.set()
    runner.join("job-x", 5)
    state = runner.state("job-x")
    assert state.status == "idle" and "live" not in state.progress


# ------------------------------------------------ re-classification stops

def test_failed_reclassification_stops_and_keeps_the_old_labels(tmp_path):
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    from test_pe_write_back import SOURCE, _walk
    from orbit8.controller import Job
    from orbit8.graphs.context import ClassificationFailed
    from orbit8.lqa_rerun import rerun_lqa
    from orbit8.schemas import IntakeBrief
    src = tmp_path / "s.json"
    src.write_text(json.dumps(
        {f"OPAQUE{i:03d}": f"line {i}" for i in range(30)}
        | SOURCE, ensure_ascii=False), encoding="utf-8")
    job = Job.init(tmp_path / "jobs", "rc", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["ko"]),
        source_files=[str(src)], pilot_size=2)
    _walk(job, "G3")
    before = (job.store.stage_dir(2) / "domain_labels.json").read_text()
    with pytest.raises(ClassificationFailed, match="could not be classified"):
        rerun_lqa(job, "ko", scope="all", reclassify_first=True,
                  provider=Scripted(fail=True))
    assert (job.store.stage_dir(2) / "domain_labels.json").read_text() == before
    assert job.store.find_attempt(5, "lqa_report.ko") == 1   # no new run


def test_server_sends_agent_info_logs_to_stderr(monkeypatch):
    from orbit8.server.app import configure_logging
    monkeypatch.delenv("ORBIT8_LOG_LEVEL", raising=False)
    configure_logging()
    configure_logging()                                 # idempotent
    logger = logging.getLogger("orbit8")
    ours = [h for h in logger.handlers if getattr(h, "_orbit8", False)]
    assert len(ours) == 1 and logger.level == logging.INFO
    assert logging.getLogger("orbit8.ai").isEnabledFor(logging.INFO)


def test_failed_fix_suggestions_never_cost_the_bug_report():
    from orbit8.bug_report import build_suggestions
    from orbit8.schemas import (BugType, Finding, LQAItem, Severity,
                                VerifiedFinding)
    item = LQAItem(uid="u1", game_keys=["K"], source="开始", target="开始",
                   findings=[VerifiedFinding(finding=Finding(
                       key="u1", bug_type=BugType.UNTRANSLATED,
                       severity=Severity.HIGH, message="untranslated",
                       evidence="开始"))])
    p = Progress("j")
    token = bind(p)
    try:
        assert build_suggestions(Scripted(fail=True), [item], game="G",
                                 source_lang="zh", locale="ko") == {}
    finally:
        unbind(token)
    assert p.snapshot()["failed"] == 1
