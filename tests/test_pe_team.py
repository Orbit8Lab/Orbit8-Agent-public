"""Stage 7: assignments, the review step, leads and activity (D20).

Done when: two users work on separate assignments at once without
overwriting each other, and a reviewer pass is recorded.
"""
from __future__ import annotations

import io
import threading
from pathlib import Path

import pytest

from orbit8.memory import RunDB
from orbit8.pe import assign as pe_assign
from orbit8.pe import source as pe_source
from orbit8.pe.store import Conflict, Forbidden, Invalid, PEStore
from orbit8.schemas import UniqueString

TEXTS = ["+10 HP", "Open the door.", "+20 HP", "Settings", "Quit",
         "+35 HP", "Credits", "Save game", "Load game", "Options"]


def _seed(job_dir: Path) -> None:
    (job_dir / "runs").mkdir(parents=True, exist_ok=True)
    db = RunDB(job_dir / "runs" / "zh.db")
    db.seed([UniqueString(uid=f"u{i:04d}", text=t, keys=[f"K{i}"])
             for i, t in enumerate(TEXTS)])
    for i, t in enumerate(TEXTS):
        db.record(f"u{i:04d}", status="mtpe", target=f"zh:{t}",
                  resolution="low_confidence")
    db.conn.close()


@pytest.fixture()
def store(tmp_path):
    return PEStore(tmp_path / "pe" / "pe.db")


@pytest.fixture()
def session(store, tmp_path):
    job_dir = tmp_path / "jobs" / "j1"
    _seed(job_dir)
    segs = pe_source.job_segments(job_dir, "zh", "all")
    return store.create_session(tenant_id="default", job_id="j1", locale="zh",
                                source_lang="en", scope="all", segments=segs,
                                by="lead")


def _items(store, sid):
    return store.segments(sid, order="file", limit=500)["items"]


def _split(store, sid, *, reviewer="rita"):
    segs = _items(store, sid)
    groups = pe_assign.by_count(segs, 2)
    return store.create_assignments(sid, [
        {"name": "A", "assignee": "alice", "reviewer": reviewer,
         "segment_ids": groups[0]},
        {"name": "B", "assignee": "bob", "reviewer": reviewer,
         "segment_ids": groups[1]}], by="lead")


# ------------------------------------------------------------------- split

def test_count_split_is_balanced_and_keeps_families_together(store, session):
    segs = _items(store, session["id"])
    groups = pe_assign.by_count(segs, 3)
    assert len(groups) == 3
    assert sorted(i for g in groups for i in g) == sorted(s["id"] for s in segs)
    hp = {s["id"] for s in segs if "HP" in s["source"]}
    assert any(hp <= set(g) for g in groups), "the HP family was split"
    sizes = [len(g) for g in groups]
    assert max(sizes) - min(sizes) <= 3


def test_range_and_type_splits(store, session):
    segs = _items(store, session["id"])
    assert [len(g) for g in pe_assign.by_range(segs, [(1, 4), (5, 10)])] == [4, 6]
    with pytest.raises(pe_assign.SplitError):
        pe_assign.by_range(segs, [(1, 5), (5, 6)])
    with pytest.raises(pe_assign.SplitError):
        pe_assign.by_range(segs, [(50, 60)])
    names, groups = pe_assign.by_type(segs)
    assert names == ["ui"] and len(groups[0]) == 10


# -------------------------------------------------------------- enforcement

def test_only_the_assignee_or_a_lead_edits(store, session):
    a, b = _split(store, session["id"])
    alice_seg = next(s for s in _items(store, session["id"])
                     if s["assignment_id"] == a["id"])
    bob_seg = next(s for s in _items(store, session["id"])
                   if s["assignment_id"] == b["id"])
    store.save(alice_seg["id"], target="改", status="draft", base_version=0,
               by="alice", lead=False)
    with pytest.raises(Forbidden):
        store.save(bob_seg["id"], target="改", status="draft", base_version=0,
                   by="alice", lead=False)
    with pytest.raises(Forbidden):
        store.lock(bob_seg["id"], by="alice", lead=False)
    store.save(bob_seg["id"], target="领导改", status="draft", base_version=0,
               by="lead", lead=True)                       # a lead may


def test_a_lead_looking_never_locks_the_assignee_out(store, session):
    """A lead opens a string in alice's part: it must not freeze for
    alice ("lead is editing this segment")."""
    from orbit8.pe.store import Locked
    a, _ = _split(store, session["id"])
    seg = next(s for s in _items(store, session["id"])
               if s["assignment_id"] == a["id"])
    looked = store.lock(seg["id"], by="lead", lead=True)
    assert looked["lock_by"] is None
    mine = store.lock(seg["id"], by="alice", lead=False)
    assert mine["lock_by"] == "alice"
    # now the lead sees alice at work and cannot type over her
    with pytest.raises(Locked):
        store.lock(seg["id"], by="lead", lead=True)
    with pytest.raises(Locked):
        store.save(seg["id"], target="x", status="draft",
                   base_version=seg["version"], by="lead", lead=True)
    store.unlock(seg["id"], by="alice")
    # a lead's lock left from before this fix: alice takes it over
    import sqlite3
    import time
    conn = sqlite3.connect(store.path)
    conn.execute("UPDATE segments SET lock_by = 'lead', lock_until = ? "
                 "WHERE id = ?", (time.time() + 100, seg["id"]))
    conn.commit()
    conn.close()
    assert store.lock(seg["id"], by="alice", lead=False)["lock_by"] == "alice"
    store.save(seg["id"], target="改", status="draft",
               base_version=seg["version"], by="alice", lead=False)


def test_an_unassigned_string_still_locks_for_whoever_opens_it(store, session):
    from orbit8.pe.store import Locked
    seg = _items(store, session["id"])[0]
    assert store.lock(seg["id"], by="lead")["lock_by"] == "lead"
    with pytest.raises(Locked):
        store.lock(seg["id"], by="other")


def test_two_editors_at_once_never_overwrite_each_other(store, session):
    a, b = _split(store, session["id"])
    segs = _items(store, session["id"])
    work = {"alice": [s for s in segs if s["assignment_id"] == a["id"]],
            "bob": [s for s in segs if s["assignment_id"] == b["id"]]}
    errors = []

    def edit(person):
        try:
            for seg in work[person]:
                store.save(seg["id"], target=f"{person}:{seg['source']}",
                           status="confirmed", base_version=0, by=person,
                           lead=False)
        except Exception as err:                         # noqa: BLE001
            errors.append(err)

    threads = [threading.Thread(target=edit, args=(p,)) for p in work]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    for seg in _items(store, session["id"]):
        owner = "alice" if seg["assignment_id"] == a["id"] else "bob"
        assert seg["target"] == f"{owner}:{seg['source']}"
        assert seg["updated_by"] == owner


def test_resplit_is_refused_once_review_started(store, session):
    with pytest.raises(Invalid):
        store.create_assignments(session["id"], [
            {"name": "X", "assignee": "rita", "reviewer": "rita",
             "segment_ids": [1]}], by="lead")
    a, _b = _split(store, session["id"])
    for seg in _items(store, session["id"]):
        if seg["assignment_id"] == a["id"]:
            store.save(seg["id"], target=seg["target"], status="confirmed",
                       base_version=0, by="alice", lead=False)
    store.submit_assignment(a["id"], by="alice", lead=False)
    with pytest.raises(Conflict):
        _split(store, session["id"])


# ------------------------------------------------------------------- review

def _decide(store, sid, assignment, person):
    for seg in _items(store, sid):
        if seg["assignment_id"] == assignment["id"]:
            store.save(seg["id"], target=seg["target"], status="confirmed",
                       base_version=seg["version"], by=person, lead=False)


def test_review_pass_returns_fixes_and_accepts(store, session):
    sid = session["id"]
    a, b = _split(store, sid)
    with pytest.raises(Conflict):                       # undecided segments
        store.submit_assignment(a["id"], by="alice", lead=False)
    _decide(store, sid, a, "alice")
    with pytest.raises(Forbidden):
        store.submit_assignment(a["id"], by="bob", lead=False)
    assert store.submit_assignment(a["id"], by="alice", lead=False)["status"] == "submitted"

    mine = [s for s in _items(store, sid) if s["assignment_id"] == a["id"]]
    with pytest.raises(Conflict):                       # under review: frozen
        store.save(mine[0]["id"], target="x", status="draft",
                   base_version=mine[0]["version"], by="alice", lead=False)
    with pytest.raises(Forbidden):
        store.review_segment(mine[0]["id"], verdict="accepted", note=None,
                             by="bob", lead=False)
    with pytest.raises(Invalid):                        # returning needs a note
        store.review_segment(mine[0]["id"], verdict="returned", note="",
                             by="rita", lead=False)
    store.review_segment(mine[0]["id"], verdict="returned",
                         note="use 生命值", by="rita", lead=False)
    with pytest.raises(Conflict):                       # others not reviewed
        store.finish_review(a["id"], by="rita", lead=False)
    back = store.finish_review(a["id"], by="rita", lead=False, accept_rest=True)
    assert back["status"] == "returned" and back["review"]["returned"] == 1

    returned = store.segment(mine[0]["id"])
    assert (returned["status"], returned["review_note"]) == ("draft", "use 生命值")
    store.save(returned["id"], target="+10 生命值", status="confirmed",
               base_version=returned["version"], by="alice", lead=False)
    again = store.submit_assignment(a["id"], by="alice", lead=False)
    assert again["review"] == {"accepted": len(mine) - 1, "returned": 0, "pending": 1}
    store.review_segment(returned["id"], verdict="accepted", note=None,
                         by="rita", lead=False)
    assert store.finish_review(a["id"], by="rita", lead=False)["status"] == "accepted"

    _decide(store, sid, b, "bob")
    with pytest.raises(Conflict) as err:                # B decided, not reviewed
        store.submit(sid, by="alice")
    assert "B (open)" in str(err.value)
    store.submit_assignment(b["id"], by="bob", lead=False)
    store.finish_review(b["id"], by="rita", lead=False, accept_rest=True)
    assert store.submit(sid, by="alice")["status"] == "submitted"

    log = store.activity(sid)
    rita = next(p for p in log["people"] if p["by"] == "rita")
    assert rita["reviews_returned"] == 1
    assert rita["reviews_accepted"] == len(_items(store, sid))
    alice = next(p for p in log["people"] if p["by"] == "alice")
    assert alice["edits"] == len(mine) + 1 and alice["confirmed"] == len(mine) + 1
    assert [i["kind"] for i in store.activity(sid, by="rita")["items"]].count("review") \
        == rita["reviews_returned"] + rita["reviews_accepted"]


def test_editing_after_acceptance_reopens_the_assignment(store, session):
    sid = session["id"]
    a, _b = _split(store, sid, reviewer=None)
    _decide(store, sid, a, "alice")
    assert store.submit_assignment(a["id"], by="alice", lead=False)["status"] == "accepted"
    seg = next(s for s in _items(store, sid) if s["assignment_id"] == a["id"])
    store.save(seg["id"], target="又改了", status="confirmed",
               base_version=seg["version"], by="alice", lead=False)
    assert store.assignment(a["id"])["status"] == "open"


def test_migration_from_v7(tmp_path):
    import sqlite3

    from orbit8.pe.store import SCHEMA_VERSION
    path = tmp_path / "pe.db"
    PEStore(path)
    conn = sqlite3.connect(path)
    for col in ("assignment_id", "review_status", "review_note"):
        conn.execute(f"ALTER TABLE segments DROP COLUMN {col}")
    conn.execute("DROP TABLE assignments")
    conn.execute("DROP TABLE reviews")
    conn.execute("PRAGMA user_version = 7")
    conn.commit()
    conn.close()
    PEStore(path)
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    cols = {r[1] for r in conn.execute("PRAGMA table_info(segments)")}
    assert {"assignment_id", "review_status", "review_note"} <= cols


# --------------------------------------------------------------------- API

fastapi = pytest.importorskip("fastapi")

USERS = {"lead": "pw-lead", "alice": "pw-alice", "bob": "pw-bob",
         "rita": "pw-rita"}


@pytest.fixture()
def api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.setenv("ORBIT8_BASIC_AUTH",
                       ",".join(f"{u}:{p}" for u, p in USERS.items()))
    monkeypatch.setenv("ORBIT8_PE_LEADS", "lead")
    jobs = tmp_path / "jobs"
    client = TestClient(create_app(jobs_root=jobs,
                                   runner=JobRunner(jobs, dry_run=True)))

    def as_(user):
        return {"auth": (user, USERS[user])}
    return client, as_


def test_api_team_flow(api):
    client, as_ = api
    r = client.post("/jobs", files={"file": ("s.json", io.BytesIO(b'{"K":"v"}'))},
                    data={"game": "G", "source_lang": "en", "target_locales": "zh",
                          "autostart": "false"}, **as_("lead"))
    jid = r.json()["job_id"]
    _seed(client.app.state.jobs_root / jid)
    sid = client.post(f"/jobs/{jid}/pe/sessions", json={"locale": "zh", "scope": "all"},
                      **as_("lead")).json()["id"]

    people = client.get("/pe/people", **as_("alice")).json()
    assert people["users"] == sorted(USERS) and people["leads"] == ["lead"]
    assert people["lead"] is False

    body = {"mode": "count", "assignments": [
        {"assignee": "alice", "reviewer": "rita"},
        {"assignee": "bob", "reviewer": "rita"}]}
    assert client.post(f"/pe/sessions/{sid}/assignments", json=body,
                       **as_("alice")).status_code == 403
    preview = client.post(f"/pe/sessions/{sid}/assignments/preview",
                          json={"mode": "count", "parts": 2}, **as_("lead")).json()
    assert [p["size"] for p in preview] and sum(p["size"] for p in preview) == 10
    parts = client.post(f"/pe/sessions/{sid}/assignments", json=body,
                        **as_("lead")).json()
    a, b = parts
    assert (a["assignee"], a["reviewer"], a["segment_count"]) == ("alice", "rita",
                                                                  preview[0]["size"])

    mine = client.get(f"/pe/sessions/{sid}/segments?assignment={a['id']}",
                      **as_("alice")).json()["items"]
    bobs = client.get(f"/pe/sessions/{sid}/segments?assignment={b['id']}",
                      **as_("alice")).json()["items"]
    assert len(mine) == a["segment_count"]
    assert client.post(f"/pe/segments/{bobs[0]['id']}/lock",
                       **as_("alice")).status_code == 403
    r = client.put(f"/pe/segments/{bobs[0]['id']}", json={
        "target": "x", "status": "draft", "base_version": 0}, **as_("alice"))
    assert r.status_code == 403 and "bob" in r.json()["detail"]

    for person, segs in (("alice", mine), ("bob", bobs)):
        for seg in segs:
            assert client.put(f"/pe/segments/{seg['id']}", json={
                "target": seg["target"], "status": "confirmed",
                "base_version": 0}, **as_(person)).status_code == 200
    for person, part in (("alice", a), ("bob", b)):
        assert client.post(f"/pe/assignments/{part['id']}/submit",
                           **as_(person)).json()["status"] == "submitted"
    r = client.post(f"/pe/segments/{mine[0]['id']}/review",
                    json={"verdict": "returned", "note": "tone"}, **as_("rita"))
    assert r.status_code == 200 and r.json()["review_status"] == "returned"
    assert client.post(f"/pe/assignments/{a['id']}/finish-review",
                       json={"accept_rest": True}, **as_("rita")).json()["status"] == "returned"
    assert client.post(f"/pe/assignments/{b['id']}/finish-review",
                       json={"accept_rest": True}, **as_("rita")).json()["status"] == "accepted"

    sub = client.post(f"/pe/sessions/{sid}/submit", **as_("alice"))
    assert sub.status_code == 409 and "not decided" in sub.json()["detail"]["message"]
    fixed = client.get(f"/pe/segments/{mine[0]['id']}", **as_("alice")).json()
    client.put(f"/pe/segments/{fixed['id']}", json={
        "target": "改好了", "status": "confirmed", "base_version": fixed["version"]},
        **as_("alice"))
    client.post(f"/pe/assignments/{a['id']}/submit", **as_("alice"))
    client.post(f"/pe/assignments/{a['id']}/finish-review", json={"accept_rest": True},
                **as_("rita"))
    assert client.post(f"/pe/sessions/{sid}/submit", **as_("alice")).status_code == 200
    assert client.post(f"/pe/sessions/{sid}/approve", json={},
                       **as_("alice")).status_code == 403
    assert client.post(f"/pe/sessions/{sid}/approve", json={},
                       **as_("lead")).json()["status"] == "approved"

    log = client.get(f"/pe/sessions/{sid}/activity", **as_("bob")).json()
    kinds = {i["kind"] for i in log["items"]}
    assert kinds == {"edit", "review", "event"}
    rita = next(p for p in log["people"] if p["by"] == "rita")
    assert rita["reviews_returned"] == 1
    csv_text = client.get(f"/pe/sessions/{sid}/activity.csv?by=rita",
                          **as_("bob")).text
    assert csv_text.startswith("﻿at,by,kind") and "returned" in csv_text
