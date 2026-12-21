"""#72 step 2 / #125 PR 5: go back to the start of a step, or undo a
source version. Later steps are superseded, nothing is deleted, and
post-editing written back since is applied again."""
from __future__ import annotations

import json
import shutil

import pytest

from orbit8 import drops as dr
from orbit8 import step_rewind as sr
from orbit8 import timeline as tl
from orbit8.progress import Progress, bind, unbind
from orbit8.rewind import UndoRefused

from test_drop_apply import ALL, DAY0, DAY30, _job, advance, by_text, send


def _step(job, phase, target=None, *, version=None):
    return next(s for s in reversed(tl.steps(job))
                if s["phase"] == phase and s.get("target") == target
                and (version is None or s.get("version") == version))


def _post_edit(job, text, target, *, session="s1"):
    """Write back one post-edit and return it as the PE store lists it."""
    row = by_text(job, "en")[text]
    edits = [{"uid": row["uid"], "status": "confirmed", "target": target,
              "snapshot": row["target"]}]
    job.apply_post_edits("en", edits, by="editor", session_id=session)
    return {"id": session, "kind": "sentences", "locale": "en",
            "written_back_at": tl._now(), "edits": edits}


def _state(job):
    """Stage files by hash, and the en run database's rows."""
    files = {rel: sr._sha(job.store.job_dir / rel)
             for rel in sr._state_files(job.store.job_dir)}
    rows = sorted((r["uid"], r["status"], r["target"])
                  for r in job._run_db("en").all_segments())
    return files, rows


@pytest.fixture
def at_g3(tmp_path):
    job = _job(tmp_path)
    assert advance(job, approve=("G0", "SA", "G1", "G2"))[0] == "G3"
    return job


# ---------------------------------------------------------- checkpoints

def test_every_step_starts_with_a_checkpoint(at_g3):
    job = at_g3
    steps = tl.steps(job)
    starts = [json.loads((job.store.job_dir / "steps" / f"{s['n']:04d}"
                          / "start.json").read_text()) for s in steps]
    assert len(starts) == len(steps)
    # file contents are kept once however many steps they outlive
    blobs = list((job.store.job_dir / "steps" / "blobs").rglob("*/*"))
    listed = sum(len(s["files"]) for s in starts)
    assert 0 < len(blobs) < listed
    # a database is copied again only when it changed
    copies = list((job.store.job_dir / "steps").glob("*/db/runs/en.db"))
    assert 0 < len(copies) < len(steps)
    lqa = json.loads((job.store.job_dir / "steps"
                      / f"{_step(job, 'LQA', 'en')['n']:04d}"
                      / "start.json").read_text())
    assert set(lqa["control"]["approvals"]) == {"G0", "G1", "G2"}
    assert "s4/attempt-01" in lqa["dirs"]


def test_a_step_records_its_ai_use(tmp_path):
    job = _job(tmp_path)
    live = Progress(job.job_id, "t")
    token = bind(live)
    try:
        with tl.recording(job, phase="LQA", action="check"):
            live.call_finished(1.0, True, 120)
            live.call_finished(2.0, True, 80)
    finally:
        unbind(token)
    step = tl.steps(job)[-1]
    assert (step["ai_calls"], step["ai_tokens"]) == (2, 200)
    # unbound (CLI, tests): nothing is claimed
    with tl.recording(job, phase="LQA", action="check"):
        pass
    assert "ai_calls" not in tl.steps(job)[-1]


# ------------------------------------------------------- go back to a step

def test_going_back_to_the_pilot_redoes_it_and_clears_g2(at_g3):
    job = at_g3
    pilot = _step(job, "PILOT", "en")
    db = job.store.job_dir / "steps" / f"{pilot['n']:04d}"
    pe = _post_edit(job, "开始游戏", "Play")
    plan = sr.plan_rewind(job, pilot["n"], post_edits=[pe]).public()
    assert plan["superseded"][0] == pilot["n"]
    assert list(plan["cleared"]) == ["G2"]
    assert any("run_summary.pilot.en" in f for f in plan["archive"])
    assert [r["id"] for r in plan["reapply"]] == ["s1"]

    record = sr.rewind(job, pilot["n"], by="lead", reason="redo the pilot",
                       post_edits=[pe])
    stage = job.derive()
    assert (stage.phase, stage.target) == ("PILOT", "en")
    assert "G2" not in job.control["approvals"]
    assert {r["status"] for r in job._run_db("en").all_segments()} == {
        "pending"}
    # the post-edit was on a translation that is gone: skipped, not forced
    assert record["reapplied_pe"][0]["skipped"] == 1
    # nothing deleted: the pilot's outputs are in the rewind's archive
    archived = job.store.job_dir / record["archived_to"] / "files"
    assert list(archived.rglob("run_summary.pilot.en.json"))
    assert job.control["rewinds"][-1]["id"] == "r1"
    assert db.is_dir()
    # and the job runs on from there
    assert advance(job, approve=("G2",))[0] == "G3"


def test_going_back_to_lqa_keeps_post_editing(at_g3):
    job = at_g3
    lqa = _step(job, "LQA", "en")
    pe = _post_edit(job, "开始游戏", "Play")
    record = sr.rewind(job, lqa["n"], by="lead", reason="LQA rules changed",
                       post_edits=[pe])
    assert record["cleared_approvals"] == {}
    assert record["reapplied_pe"][0]["applied"] == 1
    assert by_text(job, "en")["开始游戏"]["target"] == "Play"
    assert (job.derive().phase, job.derive().target) == ("LQA", "en")
    # attempt folders as LQA found them (none yet): the next report goes
    # where the first one went
    assert job.store.latest_attempt(5) is None
    advance(job)
    assert job.store.find_attempt(5, "lqa_report.en") == 1


def test_superseded_steps_on_the_status_bar(at_g3):
    job = at_g3
    lqa = _step(job, "LQA", "en")
    sr.rewind(job, lqa["n"], by="lead", reason="again")
    view = tl.timeline(job)
    lane = view["versions"][0]
    runs = {r["n"]: r for c in lane["phases"] for r in c["runs"]
            if r.get("n")}
    assert runs[lqa["n"]]["superseded"] == "r1"
    assert not runs[lqa["n"]].get("rewindable")
    assert runs[_step(job, "PILOT", "en")["n"]]["rewindable"] is True
    cell = next(c for c in lane["phases"] if c["phase"] == "LQA")
    assert cell["seconds"] is None            # superseded runs don't count
    # a superseded step cannot be gone back to again
    with pytest.raises(UndoRefused, match="superseded"):
        sr.plan_rewind(job, lqa["n"])
    # the cleared approval shows where it was
    pilot = _step(job, "PILOT", "en")
    sr.rewind(job, pilot["n"], by="lead", reason="pilot again")
    cell = next(c for c in tl.timeline(job)["versions"][0]["phases"]
                if c["phase"] == "PILOT")
    assert cell["undone"][-1]["gate"] == "G2"
    assert "went back to step" in cell["undone"][-1]["reason"]


def test_what_cannot_be_gone_back_to(at_g3):
    job = at_g3
    with pytest.raises(UndoRefused, match="no step 999"):
        sr.plan_rewind(job, 999)
    first = tl.steps(job)[0]
    (job.store.job_dir / "steps" / f"{first['n']:04d}" / "start.json").unlink()
    with pytest.raises(UndoRefused, match="before steps were checkpointed"):
        sr.plan_rewind(job, first["n"])
    lqa = _step(job, "LQA", "en")
    with pytest.raises(UndoRefused, match="say why"):
        sr.rewind(job, lqa["n"], by="lead", reason=" ")


def test_a_failed_rewind_changes_nothing(at_g3):
    job = at_g3
    pe = _post_edit(job, "开始游戏", "Play")
    before, control = _state(job), job.control

    def broken(session):
        raise RuntimeError("store offline")
    with pytest.raises(UndoRefused, match="nothing was changed"):
        sr.rewind(job, _step(job, "LQA", "en")["n"], by="lead", reason="x",
                  post_edits=[pe], reapply=broken)
    assert _state(job) == before
    assert job.control == control
    assert not (job.store.job_dir / "rewound").exists() or not list(
        (job.store.job_dir / "rewound").iterdir())


# ---------------------------------------------------------- undo a version

@pytest.fixture
def on_v2(tmp_path):
    job = _job(tmp_path)
    assert advance(job, approve=ALL)[0] == "done"
    send(job, {"strings.json": DAY30})
    assert advance(job, approve=("SA", "G1", "G2"))[0] == "G3"
    return job


def test_undoing_a_version_returns_to_the_one_before(on_v2):
    job = on_v2
    v2_steps = [s["n"] for s in tl.steps(job) if s.get("version") == 2]
    plan = sr.plan_undo_version(job, 2).public()
    assert plan["superseded"] == v2_steps
    assert "drops/d02/applied.json" in plan["archive"]
    # a step of version 2 cannot be gone back past its first
    with pytest.raises(UndoRefused, match="undo the version"):
        sr.plan_rewind(job, v2_steps[0])

    record = sr.undo_version(job, 2, by="lead", reason="wrong file")
    assert record["kind"] == "version" and record["version"] == 2
    control = job.control
    assert "drop_round" not in control
    assert set(control["approvals"]) == set(ALL) - {"SA"}
    assert {r["text"] for r in job._run_db("en").all_segments()} == set(
        DAY0.values())
    assert job.derive().phase == "INCREMENTAL"
    assert not (dr._dir(job, 2) / "applied.json").exists()
    assert not (dr._dir(job, 2) / "previous").exists()
    assert job.store.latest_attempt(4) == 1   # version 2's are gone
    rec = dr.review(job, 2)
    assert rec.state == "pending" and "undone" in rec.corrections[-1].note

    view = tl.timeline(job)
    assert [(v["n"], v["undone"]) for v in view["versions"]] == [
        (1, False), (2, True)]

    # confirmed again, it applies again and runs as before
    dr.confirm(job, 2, by="lead")
    assert advance(job, approve=("SA", "G1", "G2"))[0] == "G3"
    lane = tl.timeline(job)["versions"][1]
    assert lane["current"] and not lane["undone"]
    runs = [r for c in lane["phases"] for r in c["runs"] if r.get("n")]
    assert {r["n"] for r in runs if r.get("superseded")} == set(v2_steps)


def test_what_cannot_be_undone(tmp_path, on_v2):
    first = _job(tmp_path / "other")
    advance(first, approve=ALL)
    with pytest.raises(UndoRefused, match="on the first"):
        sr.plan_undo_version(first, 1)
    job = on_v2
    with pytest.raises(UndoRefused, match="only the version the job is on"):
        sr.plan_undo_version(job, 1)
    n = dr.next_number(job)
    path = dr.files_dir(job, n) / "strings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(DAY30, ensure_ascii=False), encoding="utf-8")
    dr.receive(job, [path], by="lead", n=n)
    with pytest.raises(UndoRefused, match="discard it first"):
        sr.plan_undo_version(job, 2)
    dr.discard(job, n, by="lead")
    assert sr.plan_undo_version(job, 2).kind == "version"
    for snap in (job.store.job_dir / "snapshots").glob("drop-d02-*"):
        shutil.rmtree(snap)
    with pytest.raises(UndoRefused, match="no snapshot"):
        sr.plan_undo_version(job, 2)


# --------------------------------------------------------- estimates, API

def test_the_estimate_is_last_times_ai_use():
    est = sr._estimate([{"ai_calls": 3, "ai_tokens": 900},
                        {"ai_calls": 0, "ai_tokens": 0}, {}])
    assert est == {"ai_calls": 3, "ai_tokens": 900, "steps_with_ai": 1,
                   "unknown_steps": 1}


def test_the_rewind_routes(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    from orbit8.server import undo_api
    monkeypatch.delenv("ORBIT8_PE_LEADS", raising=False)
    monkeypatch.delenv("ORBIT8_BASIC_AUTH", raising=False)
    job = _job(tmp_path)
    advance(job, approve=("G0", "SA", "G1", "G2"))
    root = job.store.root
    client = TestClient(create_app(jobs_root=root,
                                   runner=JobRunner(root, dry_run=True)))
    base = f"/jobs/{job.job_id}"
    lqa = _step(job, "LQA", "en")["n"]
    p = client.get(f"{base}/rewind/preview", params={"step": lqa}).json()
    assert p["can"] and p["allowed"] and p["superseded"][0] == lqa
    assert client.get(f"{base}/rewind/preview",
                      params={"step": 999}).json()["can"] is False
    assert client.post(f"{base}/rewind", json={"step": lqa, "reason": " "}
                       ).status_code == 422
    r = client.post(f"{base}/rewind", json={"step": lqa, "reason": "again"})
    assert r.status_code == 200, r.text
    assert r.json()["rewind"]["to_step"] == lqa
    assert client.post(f"{base}/rewind", json={"step": lqa, "reason": "x"}
                       ).status_code == 409
    v = client.get(f"{base}/versions/2/undo-preview").json()
    assert v["can"] is False and "first" in v["refused"]
    monkeypatch.setattr(undo_api, "is_lead", lambda user: False)
    pilot = _step(job, "PILOT", "en")["n"]
    assert client.post(f"{base}/rewind", json={"step": pilot, "reason": "x"}
                       ).status_code == 403
