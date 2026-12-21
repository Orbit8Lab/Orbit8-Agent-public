"""Undo a gate approval (#39): snapshot on approve, one gate at a time,
restore the databases, archive later artifacts, re-apply human edits."""
from __future__ import annotations

import io
import json
import sqlite3
import time
from pathlib import Path

import pytest

from orbit8.controller import POST_EDITED, Job
from orbit8.pe import source as pe_source
from orbit8.pe.store import PEStore
from orbit8.rewind import UndoRefused, latest_snapshot
from orbit8.schemas import IntakeBrief

SOURCE = {
    "UI_START": "开始游戏",
    "UI_QUIT": "退出",
    "DLG_WOLF_01": "狼人在黑夜中睁开了眼睛。",
    "ITEM_SWORD": "传说之剑：攻击力+10",
}


def _new_job(root: Path, job_id: str = "undo-ko") -> Job:
    source = root / f"{job_id}.json"
    source.write_text(json.dumps(SOURCE, ensure_ascii=False), encoding="utf-8")
    intake = IntakeBrief(game="ExampleGame", source_lang="zh",
                         target_locales=["ko"], genre=["werewolf"])
    return Job.init(root / "jobs", job_id, intake=intake,
                    source_files=[str(source)], pilot_size=2)


@pytest.fixture()
def job(tmp_path: Path) -> Job:
    return _new_job(tmp_path)


@pytest.fixture()
def store(tmp_path: Path) -> PEStore:
    return PEStore(tmp_path / "pe" / "pe.db")


def _walk(job: Job, until: str) -> None:
    for gate, by in [("G0", "a"), ("SA", "r"), ("G1", "b"), ("G2", "c"),
                     ("G3", "d"), ("G4", "e")]:
        if job.approved(gate) or (gate == "SA"
                                  and not job.source_review_enabled()):
            continue
        for _ in range(200):
            if job.derive().gate == gate:
                break
            job.next_step(dry_run=True)
        else:
            raise AssertionError(f"never reached {gate}: {job.derive()}")
        if gate == until:
            return
        job.approve(gate, by=by)


def _rows(job: Job):
    return {r["uid"]: (r["status"], r["target"], r["resolution"],
                       len(r["findings"]))
            for r in job._run_db("ko").all_segments()}


def _tm(job: Job):
    conn = sqlite3.connect(job.store.tm_path())
    try:
        return sorted(conn.execute("SELECT source, target, origin FROM tm"))
    finally:
        conn.close()


def _post_edits(store: PEStore, job: Job):
    out = []
    for s in store.sessions_for_job(job.job_id):
        if s.get("written_back_at"):
            out.append({"id": s["id"], "kind": s["kind"], "locale": s["locale"],
                        "written_back_at": s["written_back_at"],
                        "edits": store.decided(s["id"])})
    return out


# ------------------------------------------------------------- snapshot

def test_approving_a_gate_takes_a_snapshot(job):
    _walk(job, "G1")
    job.approve("G1", by="dev")
    snap = latest_snapshot(job, "G1")
    meta = json.loads((snap / "snapshot.json").read_text())
    assert meta["gate"] == "G1" and "runs/ko.db" in meta["dbs"]
    assert any(f.startswith("s3/") for f in meta["files"])
    # the freeze happened AFTER the snapshot: it is not in it
    assert not any("glossary.v1" in f for f in meta["files"])
    assert (snap / "db" / "runs" / "ko.db").exists()


# -------------------------------------------------------------- undo G3

def test_undo_g3_restores_the_queue_and_tm_and_archives_later_work(job):
    _walk(job, "G3")
    before_rows, before_tm = _rows(job), _tm(job)
    assert any(s in ("mtpe", "flagged") for s, *_ in before_rows.values())
    job.approve("G3", by="pm")
    _walk(job, "G4")                         # testing produced a test plan
    assert job.store.exists(6, "test_plan.ko")
    assert _rows(job) != before_rows         # G3 accepted the queue

    with pytest.raises(UndoRefused, match="undo G3 first|most recent"):
        job.undo_approval("G2", by="lead", reason="oops")
    record = job.undo_approval("G3", by="lead", reason="LQA must be redone")

    assert _rows(job) == before_rows and _tm(job) == before_tm
    assert not job.store.exists(6, "test_plan.ko")
    archived = job.store.job_dir / record["archived_to"] / "files"
    assert any(p.name.startswith("test_plan.ko") for p in archived.rglob("*"))
    stage = job.derive()
    assert stage.gate == "G3" and not job.approved("G3")
    control = json.loads((job.store.job_dir / "job.json").read_text())
    assert control["revocations"][-1]["gate"] == "G3"
    assert control["revocations"][-1]["reason"] == "LQA must be redone"
    # re-approving runs the normal path and snapshots again
    job.approve("G3", by="pm")
    assert job.approved("G3")


def test_post_edits_written_back_after_the_snapshot_survive_the_undo(job, store):
    _walk(job, "G3")
    job.approve("G3", by="pm")
    segs = pe_source.job_segments(job.store.job_dir, "ko", "all")
    session = store.create_session(tenant_id="default", job_id=job.job_id,
                                   locale="ko", source_lang="zh", scope="all",
                                   segments=segs, by="ed")
    items = store.segments(session["id"], order="file", limit=50)["items"]
    seg = items[0]
    store.save(seg["id"], target="사람이 고친 번역", status="confirmed",
               base_version=seg["version"], by="ed")
    for other in items[1:]:
        store.save(other["id"], target=other["target"], status="rejected",
                   base_version=other["version"], by="ed")
    store.submit(session["id"], by="ed")
    store.approve(session["id"], by="lead")
    job.apply_post_edits("ko", store.decided(session["id"]), by="lead",
                         session_id=session["id"])
    store.mark_written_back(session["id"], by="lead", result={})

    preview = job.undo_preview("G3", post_edits=_post_edits(store, job))
    assert [s["id"] for s in preview["reapply"]] == [session["id"]]
    record = job.undo_approval("G3", by="lead", reason="redo",
                               post_edits=_post_edits(store, job))
    row = job._run_db("ko").get(seg["uid"])
    assert (row["target"], row["resolution"]) == ("사람이 고친 번역", POST_EDITED)
    assert ("사람이 고친 번역" in [t for _s, t, o in _tm(job) if o == "human"])
    assert record["reapplied_pe"][0]["id"] == session["id"]


def test_a_failed_reapply_rolls_back_and_changes_nothing(job):
    _walk(job, "G3")
    job.approve("G3", by="pm")
    rows, tm = _rows(job), _tm(job)
    files = sorted(p.relative_to(job.store.job_dir).as_posix()
                   for p in job.store.job_dir.rglob("s*/**/*") if p.is_file())
    bad = [{"id": "x", "kind": "sentence", "locale": "zz",
            "written_back_at": "2999-01-01T00:00:00+00:00", "edits": []}]
    with pytest.raises(UndoRefused, match="nothing was changed"):
        job.undo_approval("G3", by="lead", reason="r", post_edits=bad)
    assert job.approved("G3") and _rows(job) == rows and _tm(job) == tm
    assert files == sorted(p.relative_to(job.store.job_dir).as_posix()
                           for p in job.store.job_dir.rglob("s*/**/*")
                           if p.is_file())
    assert "revocations" not in job.control


def test_undo_g1_archives_the_frozen_glossary(job):
    _walk(job, "G1")
    job.approve("G1", by="dev")
    frozen = job.store.stage_dir(3) / "glossary.v1.ko.json"
    assert frozen.exists()
    job.undo_approval("G1", by="lead", reason="term list was wrong")
    assert not frozen.exists() and job.derive().gate == "G1"


# --------------------------------------------------------- no snapshot

def test_old_approval_needs_best_effort(job):
    _walk(job, "G3")
    job.approve("G3", by="pm")
    # simulate an approval made before snapshots existed
    import shutil
    shutil.rmtree(job.store.job_dir / "snapshots")
    time.sleep(1.1)
    _walk(job, "G4")
    with pytest.raises(UndoRefused, match="before approvals were snapshotted"):
        job.undo_approval("G3", by="lead", reason="r")
    rows = _rows(job)
    record = job.undo_approval("G3", by="lead", reason="r", best_effort=True)
    assert record["best_effort"] and record["not_reversed"]
    assert _rows(job) == rows                       # databases untouched
    assert not job.store.exists(6, "test_plan.ko")  # later file archived
    assert job.derive().gate == "G3"


def test_reason_is_required(job):
    _walk(job, "G1")
    job.approve("G1", by="dev")
    with pytest.raises(UndoRefused, match="say why"):
        job.undo_approval("G1", by="lead", reason="  ")


# ------------------------------------------------------------------ API

@pytest.fixture
def client(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.delenv("ORBIT8_PE_LEADS", raising=False)
    jobs = tmp_path / "jobs"
    return TestClient(create_app(jobs_root=jobs,
                                 runner=JobRunner(jobs, dry_run=True)))


def _api_job(client) -> Job:
    r = client.post("/jobs", files={"file": ("s.json", io.BytesIO(
        json.dumps(SOURCE, ensure_ascii=False).encode()))},
        data={"game": "G", "source_lang": "zh", "target_locales": "ko",
              "autostart": "false"})
    job = Job(client.app.state.jobs_root, r.json()["job_id"])
    _walk(job, "G1")
    job.approve("G1", by="dev")
    return job


def test_api_preview_and_undo(client):
    job = _api_job(client)
    base = f"/jobs/{job.job_id}/approvals"
    p = client.get(f"{base}/G0/undo-preview").json()
    assert p["can_undo"] is False and "undo G1 first" in p["refused"]
    p = client.get(f"{base}/G1/undo-preview").json()
    assert p["can_undo"] and p["snapshot"] and p["allowed"]
    assert any("glossary.v1" in f for f in p["archive"])
    assert client.post(f"{base}/G1/undo", json={"reason": " "}).status_code == 422
    r = client.post(f"{base}/G1/undo", json={"reason": "wrong terms"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "G1" not in body["job"]["approvals"]
    assert body["job"]["revocations"][-1]["gate"] == "G1"
    assert client.post(f"{base}/G1/undo", json={"reason": "x"}).status_code == 409
    assert client.get(f"{base}/G9/undo-preview").status_code == 404


def test_api_undo_is_lead_only_and_refused_while_running(client, monkeypatch):
    job = _api_job(client)
    url = f"/jobs/{job.job_id}/approvals/G1/undo"
    from orbit8.server import undo_api
    monkeypatch.setattr(undo_api, "is_lead", lambda user: False)
    assert client.post(url, json={"reason": "x"}).status_code == 403
    monkeypatch.setattr(undo_api, "is_lead", lambda user: True)
    from orbit8.server.runner import RunState
    monkeypatch.setattr(client.app.state.runner, "state",
                        lambda job_id: RunState(status="running"))
    assert client.post(url, json={"reason": "x"}).status_code == 409
    assert job.approved("G1")


def test_snapshots_and_archives_stay_out_of_the_job_file_list(tmp_path):
    from orbit8.outputs import list_job_files
    job_dir = tmp_path / "jobs" / "j"
    for rel in ("s3/glossary.v1.ko.json",
                "snapshots/G1-20261114T000000Z/stages/s3/glossary.v1.ko.json",
                "revoked/G2-20261114T000000Z/files/s4/x.json"):
        (job_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (job_dir / rel).write_text("{}", encoding="utf-8")
    paths = [f["path"] for f in list_job_files(job_dir, tmp_path)]
    assert len(paths) == 1 and paths[0].endswith("s3/glossary.v1.ko.json")
