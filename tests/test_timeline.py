"""#72 step 1 / #125 PR 4: the status bar's timeline. Each step is timed
and keeps its outputs as it left them; lanes are source versions."""
from __future__ import annotations

import json
import shutil

import pytest

from orbit8 import outputs as job_outputs
from orbit8 import timeline as tl

from test_drop_apply import ALL, DAY30, _job, advance, by_text, send


@pytest.fixture
def day0(tmp_path):
    job = _job(tmp_path)
    assert advance(job, approve=ALL)[0] == "done"
    return job


def _lane(view, n):
    return next(v for v in view["versions"] if v["n"] == n)


def _cell(lane, phase):
    return next(c for c in lane["phases"] if c["phase"] == phase)


# ------------------------------------------------------------ the log

def test_every_step_is_timed_with_its_outputs(day0):
    log = tl.steps(day0)
    assert [s["n"] for s in log] == list(range(1, len(log) + 1))
    assert {s["phase"] for s in log} == set(tl.PHASES)
    for step in log:
        assert step["status"] == "done" and step["version"] == 1
        assert step["seconds"] is not None and step["finished_at"]
    # six strings: the pilot translates them all
    translate = next(s for s in log if s["phase"] == "PILOT"
                     and s["target"] == "en")
    paths = [o["path"] for o in translate["outputs"]]
    assert any(p.endswith("run_summary.pilot.en.json") for p in paths)
    assert {"runs/en.db", "assets/tm.db"} <= set(translate["databases"])
    for out in translate["outputs"]:
        assert out["copy"] and len(out["sha256"]) == 64
        assert tl.output_copy(day0, translate["n"], out["path"]).is_file()


def test_a_copy_stays_as_the_step_left_it(day0):
    step = next(s for s in tl.steps(day0) if s["phase"] == "INTAKE"
                and s["outputs"])
    rel = step["outputs"][0]["path"]
    before = (day0.store.job_dir / rel).read_bytes()
    (day0.store.job_dir / rel).write_text("{}", encoding="utf-8")
    assert tl.output_copy(day0, step["n"], rel).read_bytes() == before
    # only what the step logged is served
    assert tl.output_copy(day0, step["n"], "job.json") is None
    assert tl.output_copy(day0, step["n"], "../../job.json") is None
    assert tl.output_copy(day0, 999, rel) is None


def test_a_failed_step_is_logged_and_still_fails(tmp_path, monkeypatch):
    job = _job(tmp_path)
    assert advance(job)[0] == "G0"
    job.approve("G0", by="pm")             # next: INGEST

    def broken(stage, provider, dry_run):
        (job.store.job_dir / "s1").mkdir(exist_ok=True)
        (job.store.job_dir / "s1" / "half.json").write_text("{}")
        raise RuntimeError("disk full")
    monkeypatch.setattr(job, "_do_ingest", broken)
    with pytest.raises(RuntimeError, match="disk full"):
        job.next_step(None, dry_run=True)
    last = tl.steps(job)[-1]
    assert (last["phase"], last["status"]) == ("INGEST", "error")
    assert "disk full" in last["error"]
    assert [o["path"] for o in last["outputs"]] == ["s1/half.json"]


def test_logging_never_breaks_a_step(tmp_path, monkeypatch):
    job = _job(tmp_path)

    def boom(*a, **k):
        raise OSError("read-only")
    monkeypatch.setattr(tl, "_finish", boom)
    monkeypatch.setattr(tl, "scan", boom)
    assert advance(job, approve=ALL)[0] == "done"
    assert tl.steps(job) == []


def test_the_files_tab_does_not_list_step_copies(day0):
    root = day0.store.root.resolve().parent
    files = job_outputs.list_job_files(day0.store.job_dir, root)
    assert files and not any("/steps/" in f["path"] for f in files)


# ---------------------------------------------------------- the lanes

def test_one_lane_per_source_version(day0):
    job = day0
    send(job, {"strings.json": DAY30})
    assert advance(job, approve=("G1", "G2", "SA"))[0] == "G3"
    view = tl.timeline(job)
    assert [v["n"] for v in view["versions"]] == [1, 2]
    assert (view["phase"], view["gate"], view["version"]) == (
        "FLAGGED", "G3", 2)

    one, two = _lane(view, 1), _lane(view, 2)
    assert not one["current"] and two["current"]
    assert {c["state"] for c in one["phases"]} == {"done"}
    for gate, phase in tl.GATE_PHASE.items():
        if gate == "SA":                   # this job did not opt in
            assert _cell(one, phase)["gate"] is None
            continue
        assert _cell(one, phase)["gate"]["gate"] == gate
        assert _cell(one, phase)["gate"]["by"] == "pm"

    # the second version: its upload and confirmed comparison stand for G0
    intake = _cell(two, "INTAKE")
    assert intake["gate"]["gate"] == "review" and intake["gate"]["by"] == "lead"
    assert intake["runs"][0]["kind"] == "upload"
    assert intake["runs"][0]["by"] == "lead"
    assert _cell(two, "INGEST")["runs"][0]["action"].startswith(
        "apply source version 2")
    assert _cell(two, "FLAGGED")["state"] == "waiting"
    assert _cell(two, "TESTING")["state"] == "upcoming"
    assert _cell(two, "PRODUCTION")["gate"] is None
    assert _cell(two, "ASSET")["gate"]["gate"] == "G1"
    assert _cell(two, "TESTING")["gate"] is None

    # version 1's glossary outputs moved to drops/d02/previous; the step's
    # copy is still the version-1 file
    asset = _cell(one, "ASSET")
    run = next(r for r in asset["runs"] if any(
        o["path"] == "s3/glossary_delta.json" for o in r["outputs"]))
    assert tl.output_copy(job, run["n"], "s3/glossary_delta.json").is_file()


def test_progress_per_language_and_for_the_version(day0):
    job = day0
    send(job, {"strings.json": DAY30})
    advance(job, approve=("G1", "G2", "SA"))
    en = tl.timeline(job)["progress"]["en"]
    assert en["translated"] == en["total"] == 6
    assert (en["version_translated"], en["version_total"]) == (3, 3)
    assert en["version_post_edit"] <= en["post_edit"]


def test_on_the_first_version_progress_is_the_whole_file(day0):
    view = tl.timeline(day0)
    assert view["version"] is None and view["phase"] == "INCREMENTAL"
    assert "version_total" not in view["progress"]["ja"]
    assert {c["state"] for c in view["versions"][0]["phases"]} == {"done"}


def test_a_job_from_before_the_log_is_rebuilt_from_its_files(day0):
    job = day0
    send(job, {"strings.json": DAY30})
    advance(job, approve=("G1", "G2", "SA"))
    shutil.rmtree(job.store.job_dir / tl.STEPS_DIR)
    view = tl.timeline(job)
    assert view["recorded_since"] is None
    one = _lane(view, 1)
    production = _cell(one, "PRODUCTION")
    assert [r["kind"] for r in production["runs"]] == ["inferred"]
    assert production["seconds"] is None and production["finished_at"]
    # an output version 2 archived still counts for version 1
    assets = [o["path"] for o in _cell(one, "ASSET")["runs"][0]["outputs"]]
    assert "drops/d02/previous/s3/glossary_delta.json" in assets
    two = _lane(view, 2)
    assert any(r["kind"] == "inferred" for r in _cell(two, "INGEST")["runs"])


def test_write_backs_and_undone_approvals_show_who(day0):
    job = day0
    send(job, {"strings.json": DAY30})
    advance(job, approve=("G1", "G2", "SA"))
    row = by_text(job, "en")["设置"]
    job.apply_post_edits("en", [{"uid": row["uid"], "status": "confirmed",
                                 "target": "Options",
                                 "snapshot": row["target"]}],
                         by="editor", session_id="sess-1")
    flagged = _cell(_lane(tl.timeline(job), 2), "FLAGGED")
    back = [r for r in flagged["runs"] if r["kind"] == "write-back"]
    assert back and back[0]["by"] == "editor" and back[0]["target"] == "en"
    assert back[0]["action"] == "post-editing written back: 1 string"

    # an undone approval, as rewind.undo records it
    control = job.control
    control.setdefault("revocations", []).append(
        {"gate": "G2", "by": "lead", "at": tl._now(), "reason": "re-check"})
    job.store.save_control(control)
    pilot = _cell(_lane(tl.timeline(job), 2), "PILOT")
    assert pilot["undone"] == [{"gate": "G2", "by": "lead",
                                "at": control["revocations"][-1]["at"],
                                "reason": "re-check"}]


# ------------------------------------------------------- tasks and API

def test_a_background_task_is_a_step_where_it_wrote(day0, tmp_path):
    from orbit8.server.runner import JobRunner
    runner = JobRunner(day0.store.root, dry_run=True)

    def task(factory):
        n = day0.store.new_attempt(5)
        (day0.store.stage_dir(5, n) / "note.json").write_text("{}")
        return {"ok": True}
    runner.start_task(day0.job_id, "LQA again · en", task)
    runner.join(day0.job_id, timeout=10)
    last = tl.steps(day0)[-1]
    assert (last["kind"], last["phase"], last["action"]) == (
        "task", "LQA", "LQA again · en")


def test_the_timeline_routes(day0, tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.setenv("ORBIT8_BASIC_AUTH", "lead:pw1")
    root = day0.store.root
    client = TestClient(create_app(jobs_root=root,
                                   runner=JobRunner(root, dry_run=True)))
    auth = ("lead", "pw1")
    base = f"/jobs/{day0.job_id}/timeline"
    body = client.get(base, auth=auth).json()
    assert [v["n"] for v in body["versions"]] == [1]
    step = next(s for s in tl.steps(day0) if s["phase"] == "RELEASE")
    rel = step["outputs"][0]["path"]
    got = client.get(f"{base}/download", params={"step": step["n"],
                                                 "path": rel}, auth=auth)
    assert got.status_code == 200
    assert got.content == tl.output_copy(day0, step["n"], rel).read_bytes()
    now = client.get(f"{base}/download", params={"path": rel}, auth=auth)
    assert now.status_code == 200
    for bad in ("job.json", "../other/job.json", "runs/en.db",
                f"steps/{step['n']:04d}/{rel}"):
        assert client.get(f"{base}/download", params={"path": bad},
                          auth=auth).status_code == 404
    assert client.get(base).status_code == 401
    assert json.loads(client.get(base, auth=auth).text)["gate"] is None
