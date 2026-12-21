"""Glossary history: versions, compare, one term across versions, restore
terms from an earlier version, the activity log, and the locked-term check
at a later G1 (glossary_history.py, glossary_log.py)."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from orbit8 import glossary_history as gh  # noqa: E402
from orbit8 import glossary_log, rewind  # noqa: E402
from orbit8.controller import ApprovalBlocked, Job  # noqa: E402
from orbit8.glossary_versions import load_latest  # noqa: E402
from orbit8.schemas import IntakeBrief  # noqa: E402

from test_drop_apply import advance, send  # noqa: E402

SOURCE = {
    "TIP_FROST": "霜蚀点会扩散。",
    "DLG_GOOD": "好人和狼人都在村里。",
    "DLG_MOON": "血月升起时，狼人会出现。",
}
V1 = {
    "霜蚀点": {"translation": "Frost Point", "type": "other", "locked": True},
    "狼人": {"translation": "Werewolf", "type": "role", "locked": True},
    "好人": {"translation": "Good Guy", "type": "role", "locked": True},
}


def _walk(job: Job, until: str, *, max_steps: int = 200) -> None:
    for gate, by in [("G0", "pm"), ("SA", "lead"), ("G1", "dev"),
                     ("G2", "client"), ("G3", None)]:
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


class Api:
    def __init__(self, client, job: Job):
        self.client, self.job = client, job
        self.base = f"/jobs/{job.job_id}"

    def get(self, path, expect=200, **params):
        r = self.client.get(self.base + path, params=params)
        assert r.status_code == expect, r.text
        return r.json()

    def post(self, path, body, expect=200):
        r = self.client.post(self.base + path, json=body)
        assert r.status_code == expect, r.text
        return r.json()

    def segments(self, sid):
        return {s["source"]: s for s in self.client.get(
            f"/pe/sessions/{sid}/segments?limit=500").json()["items"]}

    def save(self, seg, target, status):
        r = self.client.put(f"/pe/segments/{seg['id']}", json={
            "target": target, "status": status,
            "base_version": seg["version"]})
        assert r.status_code == 200, r.text

    def approve(self, sid):
        for seg in self.segments(sid).values():
            if seg["status"] not in ("confirmed", "rejected", "removed"):
                self.save(seg, seg["target"], "rejected")
        assert self.client.post(f"/pe/sessions/{sid}/submit").status_code == 200
        r = self.client.post(f"/pe/sessions/{sid}/approve", json={})
        assert r.status_code == 200, r.text
        self.client.app.state.runner.join(self.job.job_id, timeout=60)
        return r.json()["write_back"]


@pytest.fixture()
def api(tmp_path: Path) -> Api:
    """v1 from G1; v2 from a glossary session: 霜蚀点 → Frost Node,
    好人 removed, 血月 added."""
    from fastapi.testclient import TestClient

    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    jobs = tmp_path / "jobs"
    client = TestClient(create_app(jobs_root=jobs,
                                   runner=JobRunner(jobs, dry_run=True)))
    r = client.post("/jobs", files={"file": ("s.json", io.BytesIO(
        json.dumps(SOURCE, ensure_ascii=False).encode()))},
        data={"game": "G", "source_lang": "zh", "target_locales": "en",
              "autostart": "false"})
    job = Job(client.app.state.jobs_root, r.json()["job_id"])
    _walk(job, "G1")
    (job.store.stage_dir(3) / "t1.en.staged.json").write_text(
        json.dumps({"terms": V1}, ensure_ascii=False), encoding="utf-8")
    job.approve("G1", by="dev")
    _walk(job, "G3")
    a = Api(client, job)
    sid = a.post("/pe/sessions", {"locale": "en", "kind": "glossary"},
                 expect=201)["id"]
    segs = a.segments(sid)
    a.save(segs["霜蚀点"], "Frost Node", "confirmed")
    a.save(segs["好人"], segs["好人"]["target"], "removed")
    r = client.post(f"/pe/sessions/{sid}/terms",
                    json={"term": "血月", "target": "Blood Moon"})
    assert r.status_code == 201, r.text
    a.save(a.segments(sid)["血月"], "Blood Moon", "confirmed")
    assert a.approve(sid)["version"] == 2
    return a


# ------------------------------------------------- versions and compare

def test_versions_say_when_who_and_what_changed(api):
    versions = api.get("/glossary/versions", locale="en")
    assert [v["version"] for v in versions] == [2, 1]
    v2, v1 = versions
    assert (v2["made_by"], v2["based_on"]) == ("post-edit", 1)
    assert v2["session_id"] and v2["changes"] == {
        "added": 1, "removed": 1, "changed": 1}
    assert (v1["made_by"], v1["terms"], v1["changes"]) == ("G1", 3, None)
    assert api.get("/glossary/versions", expect=400, locale="xx")


def test_compare_two_versions(api):
    d = api.get("/glossary/diff", locale="en", **{"from": 1, "to": 2})
    assert [r["term"] for r in d["added"]] == ["血月"]
    assert [r["term"] for r in d["removed"]] == ["好人"]
    assert [(r["term"], r["from"]["translation"], r["to"]["translation"])
            for r in d["changed"]] == [("霜蚀点", "Frost Point", "Frost Node")]
    assert api.get("/glossary/diff", expect=404, locale="en",
                   **{"from": 1, "to": 9})


def test_one_term_across_versions(api):
    rows = api.get("/glossary/term-history", locale="en", term="霜蚀点")
    assert [(r["version"], r["entry"]["translation"]) for r in rows] == [
        (1, "Frost Point"), (2, "Frost Node")]
    gone = api.get("/glossary/term-history", locale="en", term="好人")
    assert gone[1]["entry"] is None
    api.get("/glossary/term-history", expect=404, locale="en", term="不存在")


# ----------------------------------------------------------- restore

def test_restore_terms_from_an_earlier_version(api):
    session = api.post("/glossary/restore", {
        "locale": "en", "from_version": 1,
        "terms": ["霜蚀点", "好人", "血月", "狼人"]}, expect=201)
    assert "restore from v1" in session["title"]
    segs = api.segments(session["id"])
    assert set(segs) == {"霜蚀点", "好人", "血月"}     # 狼人 is unchanged
    frost = segs["霜蚀点"]
    assert (frost["target"], frost["status"]) == ("Frost Point", "draft")
    assert frost["mt_target"] == "Frost Node"        # the snapshot: newest
    assert frost["findings"][-1]["bug_type"] == "glossary_restore"
    assert segs["好人"]["added"] and segs["好人"]["target"] == "Good Guy"
    assert segs["血月"]["status"] == "removed"
    # Nothing changes until a person confirms and the session is approved.
    assert load_latest(api.job.store.stage_dir(3), "en")[0] == 2
    api.save(frost, "Frost Point", "confirmed")
    good = api.segments(session["id"])["好人"]
    api.save(good, "Good Guy", "confirmed")
    wb = api.approve(session["id"])
    assert wb["version"] == 3 and wb["skipped"] == []
    version, terms = load_latest(api.job.store.stage_dir(3), "en")
    assert {k: v["translation"] for k, v in terms.items()} == {
        "霜蚀点": "Frost Point", "狼人": "Werewolf", "好人": "Good Guy"}
    # The strings using a restored term go back for review, as for any
    # glossary change.
    assert wb["review"]["affected"] >= 1


def test_what_a_restore_refuses(api):
    def refused(body):
        return api.post("/glossary/restore", {"locale": "en", **body},
                        expect=409)["detail"]
    assert "earlier version" in refused({"from_version": 2, "terms": ["狼人"]})
    assert "nothing to restore" in refused({"from_version": 1,
                                             "terms": ["狼人"]})
    assert "neither" in refused({"from_version": 1, "terms": ["不存在"]})
    assert "choose the terms" in refused({"from_version": 1, "terms": []})


# ------------------------------------------------------- the activity log

def test_the_log_says_who_did_what_and_when(api):
    api.post("/glossary/restore", {"locale": "en", "from_version": 1,
                                   "terms": ["霜蚀点"]}, expect=201)
    log = api.get("/glossary/log", locale="en")
    actions = [e["action"] for e in log]
    assert actions[:3] == ["restore_started", "version_written",
                           "version_frozen"]
    restore, written, frozen = log[:3]
    assert restore["terms"] == ["霜蚀点 (change)"] and restore["at"]
    assert written["version"] == "v2"
    assert set(written["changed_terms"]) == {"霜蚀点", "好人", "血月"}
    assert (written["added"], written["removed"], written["changed"]) == (1, 1, 1)
    assert (frozen["version"], frozen["by"]) == ("v1", "dev")
    assert all(e["label"] for e in log)


def test_versions_from_before_the_log_come_from_their_record(api):
    (api.job.store.job_dir / glossary_log.FILENAME).unlink()
    log = api.get("/glossary/log", locale="en")
    assert [(e["version"], e["action"], e["from_record"]) for e in log] == [
        ("v2", "version_written", True), ("v1", "version_frozen", True)]


def test_flags_are_in_the_log(api):
    seg = api.segments(api.post("/pe/sessions", {
        "locale": "en", "kind": "sentence", "scope": "all"},
        expect=201)["id"])[SOURCE["DLG_MOON"]]
    r = api.client.post(f"/pe/segments/{seg['id']}/glossary-flags",
                        json={"term": "狼人", "note": "should be Wolfkin"})
    assert r.status_code == 201, r.text
    entry = api.get("/glossary/log", locale="en")[0]
    assert (entry["action"], entry["term"], entry["string"]) == (
        "flag_raised", "狼人", "DLG_MOON")


# ------------------------------------ the check at a later G1 (#125)

STRINGS = {"MENU_START": "开始游戏", "TIP_FROST": "霜蚀点会扩散"}


def _round_job(tmp_path: Path) -> Job:
    """Locked 霜蚀点 = Frost Node at G1, delivered, then a new version of
    the sources that reaches G1 again with 霜蚀点 staged as Frost Point
    (as memory, a client file or an edit can put it there)."""
    src = tmp_path / "up" / "s.json"
    src.parent.mkdir(parents=True)
    src.write_text(json.dumps(STRINGS, ensure_ascii=False), encoding="utf-8")
    job = Job.init(tmp_path / "jobs", "r", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["en"]),
        source_files=[str(src)])
    assert advance(job, approve=("G0", "SA"))[0] == "G1"
    staged = job.store.stage_dir(3) / "t1.en.staged.json"
    payload = json.loads(staged.read_text(encoding="utf-8"))
    payload["terms"] = {"霜蚀点": {"translation": "Frost Node",
                                  "type": "other", "locked": True}}
    staged.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    job.approve("G1", by="pm")
    advance(job, approve=("G2", "G3", "G4", "G5"))
    send(job, {"s.json": {**STRINGS, "TIP_02": "前往霜蚀点"}})
    assert advance(job, approve=("G0", "SA"))[0] == "G1"
    payload = json.loads(staged.read_text(encoding="utf-8"))
    payload["terms"]["霜蚀点"] = {"translation": "Frost Point",
                                 "type": "other", "locked": True,
                                 "source": "glossary memory other v1"}
    staged.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return job


def test_a_later_g1_waits_on_a_locked_term_it_would_change(tmp_path):
    job = _round_job(tmp_path)
    [change] = gh.locked_changes(job, "en")
    assert (change["term"], change["locked"], change["becomes"],
            change["from"], change["decision"]) == (
        "霜蚀点", "Frost Node", "Frost Point", "glossary memory other v1",
        None)
    blockers = job.gate_blockers("G1")
    assert any("locked glossary term" in b and "霜蚀点" in b for b in blockers)
    with pytest.raises(ApprovalBlocked):
        job.approve("G1", by="pm")


def test_keep_puts_the_locked_rendering_back(tmp_path):
    job = _round_job(tmp_path)
    decision = gh.decide(job, "en", "霜蚀点", "keep", "lead")
    assert decision["value"] == "Frost Node"
    assert gh.locked_changes(job, "en") == []          # no longer a change
    assert job.gate_blockers("G1") == []
    job.approve("G1", by="pm")
    version, terms = load_latest(job.store.stage_dir(3), "en")
    assert (version, terms["霜蚀点"]["translation"]) == (2, "Frost Node")
    entry = next(e for e in glossary_log.read(job)
                 if e["action"] == "locked_change_kept")
    assert (entry["by"], entry["term"], entry["becomes"]) == (
        "lead", "霜蚀点", "Frost Point")


def test_accept_lets_the_change_through_until_it_changes_again(tmp_path):
    job = _round_job(tmp_path)
    gh.decide(job, "en", "霜蚀点", "accept", "lead")
    assert job.gate_blockers("G1") == []
    staged = job.store.stage_dir(3) / "t1.en.staged.json"
    payload = json.loads(staged.read_text(encoding="utf-8"))
    payload["terms"]["霜蚀点"]["translation"] = "Frost Spot"
    staged.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    [again] = gh.locked_changes(job, "en")
    assert again["decision"] is None                  # accepted another value
    gh.decide(job, "en", "霜蚀点", "accept", "lead")
    job.approve("G1", by="pm")
    assert load_latest(job.store.stage_dir(3), "en")[1]["霜蚀点"][
        "translation"] == "Frost Spot"


def test_an_undone_glossary_approval_is_in_the_log(tmp_path):
    src = tmp_path / "up" / "s.json"
    src.parent.mkdir(parents=True)
    src.write_text(json.dumps(STRINGS, ensure_ascii=False), encoding="utf-8")
    job = Job.init(tmp_path / "jobs", "u", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["en"]),
        source_files=[str(src)])
    assert advance(job, approve=("G0", "SA", "G1"))[0] == "G2"
    rewind.undo(job, "G1", by="pm", reason="wrong terms")
    entry = glossary_log.read(job)[0]
    assert (entry["action"], entry["by"], entry["removed"], entry["reason"]) == (
        "versions_removed", "pm", ["v1"], "wrong terms")
    assert entry["how"] == "undo G1 approval"
