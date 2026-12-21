"""Background work reports back in the job's chat when it ends."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from orbit8.server import run_reports
from orbit8.server.runner import JobRunner

pytest.importorskip("fastapi")

from test_actions import ChatScript, _fallback_labels, api  # noqa: E402,F401


def test_a_chat_started_reclassify_reports_its_result(api, monkeypatch):  # noqa: F811
    """Live 2026-11-18: reclassify finished and the chat said nothing."""
    import orbit8.server.chat as chat_mod
    from orbit8.server import chat_history
    client, runner, job = api
    _fallback_labels(job, n=3)
    script = ChatScript([{"tool": "reclassify", "args": {"scope": "all"}},
                         {"tool": "respond", "args": {}, "message": "Started."}])
    monkeypatch.setattr(chat_mod, "build_provider", lambda *a, **k: script)
    url = f"/jobs/{job.job_id}/chat"
    token = client.post(url, json={"message": "reclassify"}).json()["pending"]["token"]
    client.post(url, json={"message": "Yes, do it.", "confirm_token": token})
    runner.join(job.job_id, 10)
    reports = [e for e in chat_history.read(job.store.job_dir)
               if e.get("kind") == "run_report"]
    assert len(reports) == 1
    last = reports[0]
    assert last["role"] == "assistant"
    assert last["content"].startswith("**Re-classify")
    assert "finished" in last["content"]
    assert "got a new label" in last["content"]
    assert "String types now: " in last["content"]
    shown = client.get(f"/jobs/{job.job_id}/chat/history").json()["messages"]
    assert [m["kind"] for m in shown].count("run_report") == 1
    # the live session has it too, for a follow-up question
    session = client.app.state.chat_sessions.peek(job.job_id)
    assert ("orbit8", last["content"]) in session.orchestrator.history


def test_a_failed_task_reports_the_error(tmp_path):
    runner = JobRunner(tmp_path, dry_run=True)
    events = []
    runner.on_finished = lambda job_id, event: events.append(event)

    def boom(factory):
        raise RuntimeError("provider timed out")

    runner.start_task("j1", "LQA again · fr · all", boom)
    runner.join("j1", 5)
    assert events[0]["status"] == "error"
    text = run_reports.message(None, events[0])
    assert text.startswith("**LQA again · fr · all** failed")
    assert "provider timed out" in text


def test_a_report_that_fails_does_not_break_the_run(tmp_path):
    runner = JobRunner(tmp_path, dry_run=True)
    runner.on_finished = lambda job_id, event: 1 / 0
    runner.start_task("j1", "t", lambda factory: {"n": 1})
    runner.join("j1", 5)
    assert runner.state("j1").status == "idle"


def test_messages_for_lqa_and_pipeline_runs():
    lqa = run_reports.message(None, {
        "kind": "task", "label": "LQA again · ja · all", "status": "done",
        "started_at": (datetime.now(timezone.utc)
                       - timedelta(seconds=75)).isoformat(),
        "result": {"locale": "ja", "attempt": 3, "checked": 120,
                   "flagged_strings": 9, "findings_total": 12,
                   "by_severity": {"major": 4, "minor": 8, "critical": 0},
                   "block_ship": True, "deterministic_only": False}})
    assert "finished in 1m 1" in lqa
    assert "checked 120 strings, 9 flagged, 12 findings (major 4, minor 8)" in lqa
    assert "blocks shipping" in lqa
    gate = run_reports.message(None, {
        "kind": "pipeline", "status": "waiting_gate", "steps": 3,
        "gate": "G3", "action": "review translations"})
    assert gate.startswith("The run reached gate **G3** after 3 steps")
    failed = run_reports.message(None, {"kind": "pipeline", "status": "error",
                                        "steps": 1, "error": "KeyError: x"})
    assert "stopped with an error after 1 step" in failed


def test_a_pipeline_run_reports_where_it_stopped(tmp_path):
    import json
    from orbit8.controller import Job
    from orbit8.schemas import IntakeBrief
    src = tmp_path / "s.json"
    src.write_text(json.dumps({"UI_A": "你好"}), encoding="utf-8")
    Job.init(tmp_path / "jobs", "p1", source_files=[str(src)],
             intake=IntakeBrief(game="G", source_lang="zh",
                                target_locales=["ko"]))
    runner = JobRunner(tmp_path / "jobs", dry_run=True)
    events = []
    runner.on_finished = lambda job_id, event: events.append(event)
    runner.start("p1")
    runner.join("p1", 30)
    assert events and events[0]["kind"] == "pipeline"
    assert events[0]["status"] in {"waiting_gate", "idle"}
    assert events[0]["steps"] >= 1
