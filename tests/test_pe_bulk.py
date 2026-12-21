"""Bulk confirm in post-editing (#69, #127).

Done when: a preview says how many would be confirmed and why the rest
are skipped; the confirm acts on exactly what was previewed; flagged,
locked, someone else's and under-review segments are left alone; and the
whole action is one activity entry.
"""
from __future__ import annotations

import io
import json
import sqlite3

import pytest

from orbit8.pe import source as pe_source
from orbit8.pe.store import Conflict, PEStore

from test_pe_team import USERS, _items, _seed, _split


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


def _all(store, sid, **kw):
    return [{"id": s["id"], "version": s["version"], "qa": kw.get("qa", {}).get(
        s["id"], [])} for s in store.matching(sid)]


def _flag(store, segment_id, findings):
    conn = sqlite3.connect(store.path)
    conn.execute("UPDATE segments SET findings_json = ? WHERE id = ?",
                 (json.dumps(findings), segment_id))
    conn.commit()
    conn.close()


def _skips(result):
    return {s["reason"]: s["count"] for s in result["skipped"]}


def test_preview_changes_nothing_then_confirm_does_exactly_that(store, session):
    sid = session["id"]
    preview = store.bulk_confirm(sid, _all(store, sid), by="lead")
    assert preview["dry_run"] and preview["confirmed"] == 10
    assert store.session(sid)["progress"]["confirmed"] == 0

    expect = [{"id": int(k), "version": v} for k, v in preview["versions"].items()]
    done = store.bulk_confirm(sid, expect, by="lead", dry_run=False)
    assert done["confirmed"] == 10 and not done["skipped"]
    segs = _items(store, sid)
    assert {s["status"] for s in segs} == {"confirmed"}
    assert all(s["target"].startswith("zh:") for s in segs)   # as they stood

    rev = store.revisions(segs[0]["id"])[-1]
    assert rev["origin"] == "human" and rev["origin_detail"] == {"bulk": True}
    events = [e for e in store.events(sid) if e["kind"] == "bulk_confirmed"]
    assert len(events) == 1 and events[0]["detail"]["count"] == 10
    assert sorted(events[0]["detail"]["segment_ids"]) == sorted(s["id"] for s in segs)

    again = store.bulk_confirm(sid, _all(store, sid), by="lead", dry_run=False)
    assert again["confirmed"] == 0 and again["already"] == 10
    assert len([e for e in store.events(sid) if e["kind"] == "bulk_confirmed"]) == 1


def test_findings_are_skipped_unless_included_but_high_qa_needs_a_note(store, session):
    sid = session["id"]
    segs = _items(store, sid)
    _flag(store, segs[0]["id"], [{"bug_type": "terminology", "severity": "medium",
                                  "message": "term"}])
    high = {segs[1]["id"]: [{"bug_type": "placeholder", "severity": "high"}]}
    low = {segs[2]["id"]: [{"bug_type": "length", "severity": "low"}]}
    qa = {**high, **low}

    r = store.bulk_confirm(sid, _all(store, sid, qa=qa), by="lead")
    assert r["confirmed"] == 7
    assert _skips(r) == {"flagged": 2, "high_qa": 1}
    flagged = next(s for s in r["skipped"] if s["reason"] == "flagged")
    assert flagged["rows"] == [segs[0]["seq"] + 1, segs[2]["seq"] + 1]

    r = store.bulk_confirm(sid, _all(store, sid, qa=qa), by="lead",
                           include_flagged=True)
    assert r["confirmed"] == 9 and _skips(r) == {"high_qa": 1}


def test_rejected_empty_and_conflicted_are_left_alone(store, session):
    sid = session["id"]
    segs = _items(store, sid)
    store.save(segs[0]["id"], target=segs[0]["target"], status="rejected",
               base_version=0, by="lead")
    store.save(segs[1]["id"], target="", status="draft", base_version=0,
               by="lead")
    _flag(store, segs[2]["id"], [{"bug_type": "glossary_conflict"}])
    r = store.bulk_confirm(sid, _all(store, sid), by="lead", dry_run=False,
                           include_flagged=True)
    assert _skips(r) == {"rejected": 1, "empty": 1, "conflict": 1}
    after = {s["id"]: s["status"] for s in _items(store, sid)}
    assert after[segs[0]["id"]] == "rejected" and after[segs[1]["id"]] == "draft"


def test_someone_elses_locked_and_under_review_are_skipped(store, session):
    sid = session["id"]
    a, b = _split(store, sid)
    store.lock(next(s["id"] for s in _items(store, sid)
                    if s["assignment_id"] == a["id"]), by="alice", lead=False)
    r = store.bulk_confirm(sid, _all(store, sid), by="alice", lead=False)
    assert _skips(r) == {"not_yours": b["segment_count"]}
    assert r["confirmed"] == a["segment_count"]         # her own lock is fine

    r = store.bulk_confirm(sid, _all(store, sid), by="lead")
    assert _skips(r) == {"locked": 1}

    for seg in _items(store, sid):
        if seg["assignment_id"] == b["id"]:
            store.save(seg["id"], target=seg["target"], status="confirmed",
                       base_version=seg["version"], by="bob", lead=False)
    store.submit_assignment(b["id"], by="bob", lead=False)
    r = store.bulk_confirm(sid, _all(store, sid), by="lead")
    assert r["already"] == b["segment_count"]
    under = store.bulk_confirm(sid, [
        {"id": s["id"], "version": s["version"]} for s in _items(store, sid)
        if s["assignment_id"] == b["id"]], by="lead")
    assert under["confirmed"] == 0


def test_a_segment_changed_after_the_preview_is_not_confirmed(store, session):
    sid = session["id"]
    preview = store.bulk_confirm(sid, _all(store, sid), by="lead")
    first = _items(store, sid)[0]
    store.save(first["id"], target="改过了", status="draft", base_version=0,
               by="bob")
    expect = [{"id": int(k), "version": v} for k, v in preview["versions"].items()]
    done = store.bulk_confirm(sid, expect, by="lead", dry_run=False)
    assert done["confirmed"] == 9 and _skips(done) == {"changed": 1}
    assert store.segment(first["id"])["status"] == "draft"


def test_refused_once_the_session_is_submitted(store, session):
    sid = session["id"]
    store.bulk_confirm(sid, _all(store, sid), by="lead", dry_run=False)
    store.submit(sid, by="lead")
    with pytest.raises(Conflict):
        store.bulk_confirm(sid, _all(store, sid), by="lead")


# ------------------------------------------------------------------- http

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
    auth = {"auth": ("lead", USERS["lead"])}
    r = client.post("/jobs", files={"file": ("s.json", io.BytesIO(b'{"K":"v"}'))},
                    data={"game": "G", "source_lang": "en",
                          "target_locales": "zh", "autostart": "false"}, **auth)
    jid = r.json()["job_id"]
    _seed(client.app.state.jobs_root / jid)
    sid = client.post(f"/jobs/{jid}/pe/sessions",
                      json={"locale": "zh", "scope": "all"}, **auth).json()["id"]
    return client, auth, sid


def test_http_filter_preview_then_confirm(api):
    client, auth, sid = api
    segs = client.get(f"/pe/sessions/{sid}/segments?limit=100&order=file",
                      **auth).json()["items"]
    client.put(f"/pe/segments/{segs[0]['id']}", json={
        "target": "改", "status": "draft", "base_version": 0}, **auth)

    url = f"/pe/sessions/{sid}/bulk-confirm"
    preview = client.post(url, json={"statuses": ["untouched"], "q": "HP"},
                          **auth).json()
    # "+10 HP" is a draft now: the other two HP strings match.
    assert preview["dry_run"] and preview["considered"] == 2
    assert preview["confirmed"] == 2
    assert client.get(f"/pe/sessions/{sid}", **auth).json()["progress"]["confirmed"] == 0

    done = client.post(url, json={"expect": preview["versions"],
                                  "dry_run": False}, **auth).json()
    assert done["confirmed"] == 2 and not done["dry_run"]
    progress = client.get(f"/pe/sessions/{sid}", **auth).json()["progress"]
    assert progress["confirmed"] == 2 and progress["draft"] == 1
    events = client.get(f"/pe/sessions/{sid}/activity", **auth).json()["items"]
    bulk = [e for e in events if e.get("event") == "bulk_confirmed"]
    assert len(bulk) == 1 and bulk[0]["detail"]["scope"] == {"segments": 2}

    chosen = client.post(url, json={"segment_ids": [segs[0]["id"]]},
                         **auth).json()
    assert chosen["considered"] == 1 and chosen["confirmed"] == 1
    assert client.post(url, json={"segment_ids": []}, **auth).status_code == 400
    assert client.post(url, json={"statuses": ["nope"]}, **auth).status_code == 400
