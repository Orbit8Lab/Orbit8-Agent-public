"""Deleting a job compresses it into the trash; a lead restores it (with
its post-editing sessions) or deletes it for good."""
from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

from orbit8 import trash
from orbit8.memory import RunDB
from orbit8.schemas import UniqueString

pytest.importorskip("fastapi")

LEAD, EVA = ("lead", "pw1"), ("eva", "pw2")


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.setenv("ORBIT8_BASIC_AUTH", "lead:pw1,eva:pw2")
    monkeypatch.setenv("ORBIT8_PE_LEADS", "lead")
    jobs = tmp_path / "jobs"
    return TestClient(create_app(jobs_root=jobs,
                                 runner=JobRunner(jobs, dry_run=True)))


def _job(client, job_id="j-trash") -> str:
    r = client.post("/jobs", auth=LEAD,
                    files={"file": ("s.json", io.BytesIO(b'{"K":"v"}'))},
                    data={"game": "G", "source_lang": "en", "job_id": job_id,
                          "target_locales": "zh", "autostart": "false"})
    assert r.status_code == 201, r.text
    runs = client.app.state.jobs_root / job_id / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    db = RunDB(runs / "zh.db")
    db.seed([UniqueString(uid="u0", text="Start", keys=["K"])])
    db.record("u0", status="mtpe", target="开始", resolution="low_confidence")
    db.conn.close()
    return job_id


def _edited_session(client, jid: str) -> tuple[str, int]:
    sid = client.post(f"/jobs/{jid}/pe/sessions", json={"locale": "zh"},
                      auth=LEAD).json()["id"]
    seg = client.get(f"/pe/sessions/{sid}/segments", auth=LEAD).json()["items"][0]
    r = client.put(f"/pe/segments/{seg['id']}", auth=LEAD, json={
        "target": "开始游戏", "status": "confirmed", "base_version": 0})
    assert r.status_code == 200, r.text
    return sid, seg["id"]


def test_delete_compresses_the_job_and_restore_brings_it_all_back(client):
    root = client.app.state.jobs_root
    jid = _job(client)
    sid, seg_id = _edited_session(client, jid)

    assert client.delete(f"/jobs/{jid}", auth=LEAD).status_code == 204
    assert not (root / jid).exists()
    assert client.get(f"/jobs/{jid}", auth=LEAD).status_code == 404
    assert [j["job_id"] for j in client.get("/jobs", auth=LEAD).json()] == []
    assert client.get(f"/pe/sessions/{sid}", auth=LEAD).status_code == 404

    [entry] = client.get("/trash", auth=LEAD).json()
    assert entry["job_id"] == jid and entry["kind"] == "archive"
    assert entry["game"] == "G" and entry["deleted_by"] == "lead"
    assert entry["pe_sessions"] == 1
    assert 0 < entry["size_bytes"] < entry["original_bytes"]
    archive = root / trash.TRASH_DIR / f"{entry['id']}.tar.gz"
    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert "job/job.json" in names and "pe.json" in names
    # nothing half-made is left beside it
    assert sorted(p.name for p in archive.parent.iterdir()) == sorted(
        [archive.name, f"{entry['id']}.json"])

    back = client.post(f"/trash/{entry['id']}/restore", auth=LEAD)
    assert back.status_code == 200, back.text
    assert back.json()["job_id"] == jid
    assert client.get("/trash", auth=LEAD).json() == []
    assert not archive.exists()
    # the session, its edit and the edit's history are as they were
    session = client.get(f"/pe/sessions/{sid}", auth=LEAD).json()
    assert session["job_id"] == jid
    seg = client.get(f"/pe/sessions/{sid}/segments", auth=LEAD).json()["items"][0]
    assert seg["id"] == seg_id and seg["target"] == "开始游戏"
    assert seg["status"] == "confirmed"
    revs = client.get(f"/pe/segments/{seg_id}/revisions", auth=LEAD).json()
    assert [r["target"] for r in revs] == ["开始游戏"]
    # and it keeps working: the next save goes on from the same version
    r = client.put(f"/pe/segments/{seg_id}", auth=LEAD, json={
        "target": "开始", "status": "confirmed",
        "base_version": seg["version"]})
    assert r.status_code == 200, r.text


def test_delete_for_good(client):
    root = client.app.state.jobs_root
    jid = _job(client)
    client.delete(f"/jobs/{jid}", auth=LEAD)
    [entry] = client.get("/trash", auth=LEAD).json()
    assert client.delete(f"/trash/{entry['id']}", auth=LEAD).status_code == 204
    assert client.get("/trash", auth=LEAD).json() == []
    assert list((root / trash.TRASH_DIR).iterdir()) == []
    assert client.post(f"/trash/{entry['id']}/restore",
                       auth=LEAD).status_code == 404


def test_only_a_lead_uses_the_trash(client):
    jid = _job(client)
    assert client.delete(f"/jobs/{jid}", auth=EVA).status_code == 403
    client.delete(f"/jobs/{jid}", auth=LEAD)
    entry_id = client.get("/trash", auth=LEAD).json()[0]["id"]
    assert client.get("/trash", auth=EVA).status_code == 403
    assert client.post(f"/trash/{entry_id}/restore",
                       auth=EVA).status_code == 403
    assert client.delete(f"/trash/{entry_id}", auth=EVA).status_code == 403


def test_restore_refused_while_another_job_has_the_id(client):
    jid = _job(client)
    client.delete(f"/jobs/{jid}", auth=LEAD)
    entry_id = client.get("/trash", auth=LEAD).json()[0]["id"]
    _job(client, jid)                                 # a new job, same id
    r = client.post(f"/trash/{entry_id}/restore", auth=LEAD)
    assert r.status_code == 409 and "exists" in r.json()["detail"]
    assert len(client.get("/trash", auth=LEAD).json()) == 1   # still there


def test_a_failed_pack_leaves_the_job_where_it_was(client, monkeypatch):
    root = client.app.state.jobs_root
    jid = _job(client)
    sid, _ = _edited_session(client, jid)

    def broken(*a, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(trash.tarfile, "open", broken)
    with pytest.raises(OSError):
        client.delete(f"/jobs/{jid}", auth=LEAD)
    assert (root / jid / "job.json").exists()
    assert client.get(f"/pe/sessions/{sid}", auth=LEAD).status_code == 200
    assert [p.name for p in (root / trash.TRASH_DIR).iterdir()] == []


def test_jobs_deleted_before_the_trash_list_and_restore(client):
    root = client.app.state.jobs_root
    jid = _job(client, "old-job")
    legacy = root / trash.LEGACY_DIR / f"{jid}-20261101T120000Z"
    legacy.parent.mkdir()
    (root / jid).rename(legacy)
    (legacy / "deleted.json").write_text(json.dumps(
        {"job_id": jid, "by": "lead", "at": "2026-11-01T12:00:00+00:00"}))

    [entry] = client.get("/trash", auth=LEAD).json()
    assert entry["kind"] == "folder" and entry["job_id"] == jid
    assert entry["game"] == "G" and entry["pe_sessions"] is None
    assert client.post(f"/trash/{entry['id']}/restore",
                       auth=LEAD).status_code == 200
    assert (root / jid / "job.json").exists()
    assert not (root / jid / "deleted.json").exists()
    assert client.get("/trash", auth=LEAD).json() == []


@pytest.mark.parametrize("bad", ["..", ".hidden-20261101T120000Z",
                                 "x", "j-trash-2026"])
def test_entry_ids_cannot_leave_the_trash(client, bad):
    assert client.delete(f"/trash/{bad}", auth=LEAD).status_code == 404


def test_the_trash_is_the_callers_organizations(client):
    """#154: each organization has its own trash; naming another in the
    query is ignored."""
    jid = _job(client)
    client.delete(f"/jobs/{jid}", auth=LEAD)
    assert len(client.get("/trash", auth=LEAD).json()) == 1
    assert len(client.get("/trash?tenant_id=other", auth=LEAD).json()) == 1
    store = client.app.state.accounts
    store.create_tenant("other")
    store.create_user("olga", "olga-password-1", tenant_id="other",
                      role="lead")
    assert client.get("/trash", auth=("olga", "olga-password-1")).json() == []


# ------------------------------------------------- one post-editing session

def test_a_session_goes_to_the_trash_and_comes_back(client):
    root = client.app.state.jobs_root
    jid = _job(client)
    sid, seg_id = _edited_session(client, jid)
    other = client.post(f"/jobs/{jid}/pe/sessions", json={"locale": "zh"},
                        auth=LEAD).json()["id"]          # side by side
    assert client.delete(f"/pe/sessions/{sid}", auth=EVA).status_code == 403
    r = client.delete(f"/pe/sessions/{sid}", auth=LEAD)
    assert r.status_code == 200, r.text
    assert client.get(f"/pe/sessions/{sid}", auth=LEAD).status_code == 404
    assert [s["id"] for s in client.get(f"/jobs/{jid}/pe/sessions",
                                        auth=LEAD).json()] == [other]
    assert (root / jid).exists()                         # the job stays

    [entry] = client.get("/trash", auth=LEAD).json()
    assert entry["kind"] == "session" and entry["session_id"] == sid
    assert entry["job_id"] == jid and entry["locale"] == "zh"
    assert entry["decided"] == 1 and entry["segment_count"] == 1
    assert entry["deleted_by"] == "lead" and entry["game"] == "G"
    files = sorted(p.name for p in (root / trash.TRASH_DIR).iterdir())
    assert files == sorted([f"{entry['id']}.json",
                            f"{entry['id']}{trash.SESSION_DATA}"])

    back = client.post(f"/trash/{entry['id']}/restore", auth=LEAD)
    assert back.status_code == 200, back.text
    assert back.json() == {"kind": "session", "job_id": jid,
                           "session_id": sid, "standalone": False}
    assert client.get("/trash", auth=LEAD).json() == []
    seg = client.get(f"/pe/sessions/{sid}/segments", auth=LEAD).json()["items"][0]
    assert seg["id"] == seg_id and seg["target"] == "开始游戏"
    revs = client.get(f"/pe/segments/{seg_id}/revisions", auth=LEAD).json()
    assert [r["target"] for r in revs] == ["开始游戏"]


def test_a_trashed_session_needs_its_job_back_first(client):
    jid = _job(client)
    sid, _ = _edited_session(client, jid)
    client.delete(f"/pe/sessions/{sid}", auth=LEAD)
    client.delete(f"/jobs/{jid}", auth=LEAD)
    entries = {e["kind"]: e for e in client.get("/trash", auth=LEAD).json()}
    r = client.post(f"/trash/{entries['session']['id']}/restore", auth=LEAD)
    assert r.status_code == 409 and "restore the job first" in r.json()["detail"]
    assert client.post(f"/trash/{entries['archive']['id']}/restore",
                       auth=LEAD).status_code == 200
    assert client.post(f"/trash/{entries['session']['id']}/restore",
                       auth=LEAD).status_code == 200
    assert client.get(f"/pe/sessions/{sid}", auth=LEAD).status_code == 200


def test_a_trashed_session_deleted_for_good(client):
    root = client.app.state.jobs_root
    jid = _job(client)
    sid, _ = _edited_session(client, jid)
    client.delete(f"/pe/sessions/{sid}", auth=LEAD)
    [entry] = client.get("/trash", auth=LEAD).json()
    assert client.delete(f"/trash/{entry['id']}", auth=LEAD).status_code == 204
    assert list((root / trash.TRASH_DIR).iterdir()) == []
    assert client.get(f"/pe/sessions/{sid}", auth=LEAD).status_code == 404


def test_approved_but_not_written_back_is_not_deleted(client):
    jid = _job(client)
    sid, _ = _edited_session(client, jid)
    store = client.app.state.pe_store
    with store._write() as conn:                  # write-back failed
        conn.execute("UPDATE sessions SET status = 'approved', "
                     "written_back_at = NULL WHERE id = ?", (sid,))
    r = client.delete(f"/pe/sessions/{sid}", auth=LEAD)
    assert r.status_code == 409 and "write-back" in r.json()["detail"]
    with store._write() as conn:                  # now it has been
        conn.execute("UPDATE sessions SET written_back_at = 'x' "
                     "WHERE id = ?", (sid,))
    assert client.delete(f"/pe/sessions/{sid}", auth=LEAD).status_code == 200


def test_a_failed_session_trash_keeps_the_session(client, monkeypatch):
    jid = _job(client)
    sid, _ = _edited_session(client, jid)

    def broken(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(trash.gzip, "open", broken)
    with pytest.raises(OSError):
        client.delete(f"/pe/sessions/{sid}", auth=LEAD)
    assert client.get(f"/pe/sessions/{sid}", auth=LEAD).status_code == 200
    assert client.get("/trash", auth=LEAD).json() == []
