"""Stage 6: approved post-editing written back into the job (D18).

End to end on a dry-run job: MTPE queue → PE session → confirm/reject →
approve → RunDB + TM + G3 verdicts → G3; delivered files refreshed after
release; glossary write-back before G1 (staged) and after G1 (a new frozen
version + a review session for the sentences that use a changed term).
"""
from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path

import pytest

from orbit8.controller import POST_EDITED, Job
from orbit8.observation import G3_ACCEPTED, G3_EDITED, ObservationLog
from orbit8.pe import source as pe_source
from orbit8.pe.store import PEStore
from orbit8.schemas import IntakeBrief

SOURCE = {
    "UI_START": "开始游戏",
    "UI_QUIT": "退出",
    "DLG_WOLF_01": "狼人在黑夜中睁开了眼睛。",
    "ITEM_SWORD": "传说之剑：攻击力+10",
}


@pytest.fixture()
def job(tmp_path: Path) -> Job:
    source = tmp_path / "strings.json"
    source.write_text(json.dumps(SOURCE, ensure_ascii=False), encoding="utf-8")
    intake = IntakeBrief(game="ExampleGame", source_lang="zh",
                         target_locales=["ko"], genre=["werewolf"],
                         client_lang="zh-CN")
    return Job.init(tmp_path / "jobs", "wb-ko", intake=intake,
                    source_files=[str(source)], pilot_size=2)


@pytest.fixture()
def store(tmp_path: Path) -> PEStore:
    return PEStore(tmp_path / "pe" / "pe.db")


def _walk(job: Job, until: str, *, max_steps: int = 200) -> None:
    """Advance a dry-run job to the gate `until`, approving the gates
    before it (and skipping ones already approved)."""
    order = [("G0", "operator"), ("SA", "lead"), ("G1", "dev"), ("G2", "client"),
             ("G3", None)]
    for gate, by in order:
        if job.approved(gate) or (gate == "SA"
                                  and not job.source_review_enabled()):
            continue
        for _ in range(max_steps):
            if job.derive().gate == gate:
                break
            job.next_step(dry_run=True)
        else:
            raise AssertionError(f"never reached {gate}: {job.derive()}")
        if gate == until:
            return
        job.approve(gate, by=by)


def _tm_rows(job: Job):
    conn = sqlite3.connect(job.store.tm_path())
    try:
        return conn.execute("SELECT source, target, origin FROM tm "
                            "ORDER BY source, origin").fetchall()
    finally:
        conn.close()


def _session(job, store, scope="mtpe_queue"):
    segs = pe_source.job_segments(job.store.job_dir, "ko", scope)
    return store.create_session(tenant_id="default", job_id=job.job_id,
                                locale="ko", source_lang="zh", scope=scope,
                                segments=segs, by="ed")


def _decide_and_approve(store, session, decisions):
    """decisions: list of (status, target-or-None) in file order; None keeps
    the MT. Any remaining segment is rejected."""
    items = store.segments(session["id"], order="file", limit=500)["items"]
    for i, seg in enumerate(items):
        status, target = decisions[i] if i < len(decisions) else ("rejected", None)
        store.save(seg["id"], target=target or seg["target"], status=status,
                   base_version=seg["version"], by="ed")
    store.submit(session["id"], by="ed")
    store.approve(session["id"], by="lead")
    return items


# --------------------------------------------------------------- sentences

def test_mtpe_queue_to_g3_end_to_end(job, store):
    _walk(job, "G3")
    session = _session(job, store)
    items = _decide_and_approve(store, session, [
        ("confirmed", "사람이 고친 번역"),      # edited
        ("confirmed", None),                   # confirmed as the MT
    ])
    assert len(items) >= 3, "fixture needs three reviewable strings"
    result = job.apply_post_edits("ko", store.decided(session["id"]),
                                  by="lead", session_id=session["id"])
    assert result["applied"] == 2 and result["rejected"] == len(items) - 2
    assert result["skipped"] == [] and result["redelivered"] is False

    run_db = job._run_db("ko")
    edited, kept, rejected = (run_db.get(items[i]["uid"]) for i in range(3))
    assert (edited["status"], edited["target"], edited["resolution"]) == \
        ("accepted", "사람이 고친 번역", POST_EDITED)
    assert kept["status"] == "accepted" and kept["resolution"] == POST_EDITED
    assert rejected["status"] in ("mtpe", "flagged")          # still queued
    assert ("사람이 고친 번역" in [t for _s, t, o in _tm_rows(job) if o == "human"])

    log = ObservationLog(job.store.observations_path())
    assert {r["g3_verdict"] for r in log.for_uid(items[0]["uid"], "ko")} == {G3_EDITED}
    stage = job.derive()
    assert stage.gate == "G3" and "2 of" in (stage.detail or "")

    from orbit8.lqa_rerun import rerun_lqa      # #85: LQA saw the edits
    rerun_lqa(job, "ko", scope="post-edited", today="20261114")
    job.approve("G3", by="pm")                     # the queue's remainder
    assert run_db.get(items[2]["uid"])["status"] == "accepted"
    assert run_db.get(items[0]["uid"])["target"] == "사람이 고친 번역"
    # a write-back record is kept beside the job
    records = list((job.store.job_dir / "post-edits").glob("*.json"))
    assert len(records) == 1 and json.loads(records[0].read_text())["applied"] == 2


def test_write_back_is_idempotent_and_never_overwrites_newer_work(job, store):
    _walk(job, "G3")
    session = _session(job, store)
    items = _decide_and_approve(store, session, [("confirmed", "첫 번째"),
                                                 ("confirmed", "두 번째")])
    run_db = job._run_db("ko")
    # the pipeline changed the second string after the session started
    run_db.record(items[1]["uid"], status="mtpe", target="파이프라인의 새 번역")
    edits = store.decided(session["id"])
    first = job.apply_post_edits("ko", edits, by="lead", session_id=session["id"])
    assert first["applied"] == 1
    assert [s["uid"] for s in first["skipped"]] == [items[1]["uid"]]
    assert run_db.get(items[1]["uid"])["target"] == "파이프라인의 새 번역"
    again = job.apply_post_edits("ko", edits, by="lead", session_id=session["id"])
    assert again["applied"] == 0 and again["unchanged"] == 1


def test_g3_writes_human_only_for_strings_a_person_changed(job, monkeypatch):
    # Dry-run targets are "[ko]…" stubs the TM refuses; pretend they are MT.
    monkeypatch.setattr("orbit8.memory.is_dry_run_stub", lambda text: False)
    _walk(job, "G3")
    run_db = job._run_db("ko")
    queue = run_db.by_status("flagged", "mtpe")
    assert len(queue) >= 2
    run_db.record(queue[0]["uid"], status=queue[0]["status"], target="고친 번역")
    job.approve("G3", by="pm")
    origins = {(t, o) for _s, t, o in _tm_rows(job)}
    assert ("고친 번역", "human") in origins
    assert (queue[1]["target"], "machine") in origins
    assert (queue[1]["target"], "human") not in origins
    log = ObservationLog(job.store.observations_path())
    assert {r["g3_verdict"] for r in log.for_uid(queue[1]["uid"], "ko")} == {G3_ACCEPTED}


def test_after_release_the_delivered_file_is_refreshed(job, store):
    _walk(job, "G3")
    job.approve("G3", by="pm")
    for _ in range(200):
        if job.store.exists(7, "manifest"):
            break
        if job.derive().gate:
            job.approve(job.derive().gate, by="pm")
        else:
            job.next_step(dry_run=True)
    assert job.store.exists(7, "manifest")
    session = _session(job, store, scope="all")
    items = _decide_and_approve(store, session, [("confirmed", "출시 후 수정")])
    result = job.apply_post_edits("ko", store.decided(session["id"]),
                                  by="lead", session_id=session["id"])
    assert result["applied"] == 1 and result["redelivered"] is True
    lines = [json.loads(line) for line in (job.store.stage_dir(7) /
             "translated.ko.jsonl").read_text(encoding="utf-8").splitlines()]
    keys = set(items[0]["keys"])
    assert {l["target_text"] for l in lines if l["key"] in keys} == {"출시 후 수정"}
    from orbit8.schemas import DeliverablesManifest
    manifest = job.store.read(7, "manifest", DeliverablesManifest)
    assert any(session["id"] in line for line in manifest.changelog)


# ---------------------------------------------------------------- glossary

def test_two_sessions_on_one_string_the_first_approved_wins(job, store):
    """Sessions may run side by side; write-back keeps them from
    overwriting each other — the later one's edit is reported, not
    applied."""
    _walk(job, "G3")
    first, second = _session(job, store), _session(job, store)
    a = _decide_and_approve(store, first, [("confirmed", "첫 세션")])
    b = _decide_and_approve(store, second, [("confirmed", "둘째 세션")])
    one = job.apply_post_edits("ko", store.decided(first["id"]), by="lead",
                               session_id=first["id"])
    two = job.apply_post_edits("ko", store.decided(second["id"]), by="lead",
                               session_id=second["id"])
    assert one["applied"] == 1
    assert two["applied"] == 0
    assert [s["uid"] for s in two["skipped"]] == [b[0]["uid"]]
    assert job._run_db("ko").get(a[0]["uid"])["target"] == "첫 세션"


def _glossary_edits(**over):
    base = {"term": "狼人", "status": "confirmed", "target": "늑대인간",
            "snapshot": "웨어울프", "resolution": None, "added": False,
            "note": "client asked", "type": "role", "context": None}
    return {**base, **over}


def _stage_glossary(job: Job, terms: dict) -> None:
    s3 = job.store.stage_dir(3)
    (s3 / "t1.ko.staged.json").write_text(json.dumps({"terms": terms},
                                                     ensure_ascii=False))


def test_glossary_before_g1_updates_the_staged_glossary(job):
    _walk(job, "G1")
    _stage_glossary(job, {"狼人": {"translation": "웨어울프", "type": "role"},
                          "黑夜": {"translation": "밤", "type": "other"}})
    result = job.apply_glossary_edits("ko", [
        _glossary_edits(),
        _glossary_edits(term="黑夜", status="removed", target="밤", snapshot="밤"),
        _glossary_edits(term="传说之剑", target="전설의 검", snapshot="",
                        added=True, type="item"),
    ], by="lead", session_id="s1")
    assert (result["where"], result["changed"], result["removed"],
            result["added"]) == ("staged", 1, 1, 1)
    staged = json.loads((job.store.stage_dir(3) / "t1.ko.staged.json")
                        .read_text(encoding="utf-8"))["terms"]
    assert staged["狼人"] == {"translation": "늑대인간", "type": "role",
                             "locked": True, "notes": "client asked"}
    assert "黑夜" not in staged and staged["传说之剑"]["type"] == "item"
    assert not list(job.store.stage_dir(3).glob("glossary.v*.ko.json"))


def test_a_term_two_sessions_added_keeps_the_first_translation(job):
    _walk(job, "G1")
    _stage_glossary(job, {"狼人": {"translation": "웨어울프", "type": "role"}})
    first = job.apply_glossary_edits("ko", [_glossary_edits(
        term="传说之剑", target="전설의 검", snapshot="", added=True)],
        by="lead", session_id="s1")
    assert first["added"] == 1
    clash = job.apply_glossary_edits("ko", [
        _glossary_edits(term="传说之剑", target="레전드 소드", snapshot="",
                        added=True),
        _glossary_edits(term="传说之剑", target="전설의 검", snapshot="",
                        added=True)][:1], by="lead", session_id="s2")
    assert clash["added"] == 0 and "another session" in \
        clash["skipped"][0]["reason"]
    same = job.apply_glossary_edits("ko", [_glossary_edits(
        term="传说之剑", target="전설의 검", snapshot="", added=True)],
        by="lead", session_id="s3")
    assert same["skipped"] == []                  # same translation: fine
    staged = json.loads((job.store.stage_dir(3) / "t1.ko.staged.json")
                        .read_text(encoding="utf-8"))["terms"]
    assert staged["传说之剑"]["translation"] == "전설의 검"


def test_glossary_after_g1_writes_a_new_version_the_pipeline_reads(job):
    _walk(job, "G1")
    _stage_glossary(job, {"狼人": {"translation": "웨어울프", "type": "role",
                                   "locked": True}})
    job.approve("G1", by="dev")
    s3 = job.store.stage_dir(3)
    v1 = (s3 / "glossary.v1.ko.json").read_text(encoding="utf-8")
    result = job.apply_glossary_edits("ko", [_glossary_edits()], by="lead",
                                      session_id="s2")
    assert (result["where"], result["version"]) == ("frozen", 2)
    assert result["changed_terms"] == ["狼人"]
    assert (s3 / "glossary.v1.ko.json").read_text(encoding="utf-8") == v1
    v2 = json.loads((s3 / "glossary.v2.ko.json").read_text(encoding="utf-8"))
    assert v2["approved_by"] == "lead" and v2["based_on"] == 1
    assert job._glossary("ko").locked_map()["狼人"] == "늑대인간"
    # nothing changed → no empty v3
    again = job.apply_glossary_edits("ko", [_glossary_edits(snapshot="늑대인간")],
                                     by="lead", session_id="s3")
    assert again["version"] == 2 and not (s3 / "glossary.v3.ko.json").exists()


# --------------------------------------------------------------------- API

fastapi = pytest.importorskip("fastapi")


@pytest.fixture()
def client(tmp_path: Path):
    from fastapi.testclient import TestClient

    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    jobs = tmp_path / "jobs"
    return TestClient(create_app(jobs_root=jobs,
                                 runner=JobRunner(jobs, dry_run=True)))


def _api_job(client) -> Job:
    r = client.post("/jobs", files={"file": ("s.json", io.BytesIO(
        json.dumps(SOURCE, ensure_ascii=False).encode()))},
        data={"game": "G", "source_lang": "zh", "target_locales": "ko",
              "autostart": "false"})
    return Job(client.app.state.jobs_root, r.json()["job_id"])


def _decide_all(client, sid, target_for):
    for seg in client.get(f"/pe/sessions/{sid}/segments?limit=500").json()["items"]:
        target = target_for(seg)
        client.put(f"/pe/segments/{seg['id']}", json={
            "target": target or seg["target"],
            "status": "confirmed" if target else "rejected",
            "base_version": seg["version"]})


def test_api_approve_writes_back_and_refuses_while_running(client, monkeypatch):
    job = _api_job(client)
    _walk(job, "G3")
    sid = client.post(f"/jobs/{job.job_id}/pe/sessions",
                      json={"locale": "ko"}).json()["id"]
    _decide_all(client, sid, lambda seg: "API 수정" if seg["seq"] == 0 else None)
    assert client.post(f"/pe/sessions/{sid}/submit").status_code == 200

    runner = client.app.state.runner
    monkeypatch.setattr(runner, "state",
                        lambda job_id: type("S", (), {"status": "running"})())
    busy = client.post(f"/pe/sessions/{sid}/approve", json={})
    assert busy.status_code == 409 and "running" in busy.json()["detail"]
    monkeypatch.undo()

    approved = client.post(f"/pe/sessions/{sid}/approve", json={}).json()
    assert approved["status"] == "approved" and approved["written_back_at"]
    assert approved["write_back"]["applied"] == 1
    # #85: LQA on the post-edited text starts by itself, in the job's run
    # slot, and clears the G3 blocker when it is done.
    assert approved["write_back"]["post_edit_lqa"] == "started"
    runner.join(job.job_id, timeout=30)
    assert job.post_edit_lqa_pending() == {}
    first = client.get(f"/pe/sessions/{sid}/segments").json()["items"][0]
    assert job._run_db("ko").get(first["uid"])["target"] == "API 수정"
    retry = client.post(f"/pe/sessions/{sid}/write-back").json()
    assert retry["write_back"]["applied"] == 0 and retry["write_back"]["unchanged"] == 1


def test_api_glossary_after_g1_opens_a_review_session(client):
    job = _api_job(client)
    _walk(job, "G1")
    _stage_glossary(job, {"狼人": {"translation": "웨어울프", "type": "role",
                                   "locked": True}})
    job.approve("G1", by="dev")
    _walk(job, "G3")                           # translations exist now
    gsid = client.post(f"/jobs/{job.job_id}/pe/sessions",
                       json={"locale": "ko", "kind": "glossary"}).json()["id"]
    _decide_all(client, gsid, lambda seg: "늑대인간")
    client.post(f"/pe/sessions/{gsid}/submit")
    approved = client.post(f"/pe/sessions/{gsid}/approve", json={}).json()
    wb = approved["write_back"]
    assert wb["where"] == "frozen" and wb["version"] == 2
    review = wb["review"]
    assert review["affected"] == 1 and review["session_id"]
    rs = client.get(f"/pe/sessions/{review['session_id']}").json()
    assert rs["scope"] == "glossary_review" and rs["kind"] == "sentence"
    seg = client.get(f"/pe/sessions/{review['session_id']}/segments").json()["items"][0]
    assert "狼人" in seg["source"]
    assert seg["findings"][-1]["bug_type"] == "glossary_changed"
