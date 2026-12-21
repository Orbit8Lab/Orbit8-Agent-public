"""Glossary flags: a sentence post-editor flags a term to fix later, and a
glossary session picks the flags up (glossary_flags.py).

Through the real API on a dry-run job whose locked glossary has 霜蚀点 →
"Frost Point" (wrong: should be "Frost Node") and 狼人 → "Werewolf", and
whose strings also use 血月, a term the glossary lacks.
"""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from orbit8 import glossary_flags  # noqa: E402
from orbit8.controller import Job  # noqa: E402

SOURCE = {
    "TIP_FROST": "霜蚀点会扩散。",
    "DLG_MOON": "血月升起时，狼人会出现。",
    "UI_START": "开始游戏",
}
GLOSSARY = {
    "霜蚀点": {"translation": "Frost Point", "type": "other", "locked": True},
    "狼人": {"translation": "Werewolf", "type": "role", "locked": True},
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


class Scene:
    def __init__(self, client, job: Job):
        self.client, self.job = client, job
        self.sentence = self.open("sentence", scope="all")

    def open(self, kind: str, expect: int = 201, **body):
        r = self.client.post(f"/jobs/{self.job.job_id}/pe/sessions",
                             json={"locale": "en", "kind": kind, **body})
        assert r.status_code == expect, r.text
        return r.json()["id"] if expect == 201 else r.json()

    def segments(self, sid: str) -> list:
        return self.client.get(
            f"/pe/sessions/{sid}/segments?limit=500").json()["items"]

    def segment(self, sid: str, source: str) -> dict:
        return next(s for s in self.segments(sid) if s["source"] == source)

    def flag(self, key: str, term: str, expect: int = 201, **body):
        seg = self.segment(self.sentence, SOURCE[key])
        r = self.client.post(f"/pe/segments/{seg['id']}/glossary-flags",
                             json={"term": term, **body})
        assert r.status_code == expect, r.text
        return r.json()

    def flags(self, **params) -> list:
        return self.client.get(f"/jobs/{self.job.job_id}/glossary-flags",
                               params=params).json()

    def approve(self, sid: str) -> dict:
        for seg in self.segments(sid):
            if seg["status"] not in ("confirmed", "rejected", "removed"):
                self.save(seg, seg["target"], "rejected")
        assert self.client.post(f"/pe/sessions/{sid}/submit").status_code == 200
        r = self.client.post(f"/pe/sessions/{sid}/approve", json={})
        assert r.status_code == 200, r.text
        self.client.app.state.runner.join(self.job.job_id, timeout=60)
        return r.json()["write_back"]

    def save(self, seg: dict, target: str, status: str) -> None:
        r = self.client.put(f"/pe/segments/{seg['id']}", json={
            "target": target, "status": status,
            "base_version": seg["version"]})
        assert r.status_code == 200, r.text


@pytest.fixture()
def scene(tmp_path: Path) -> Scene:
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
        json.dumps({"terms": GLOSSARY}, ensure_ascii=False), encoding="utf-8")
    job.approve("G1", by="dev")
    _walk(job, "G3")
    return Scene(client, job)


# ----------------------------------------------------------- flagging

def test_an_editor_flags_a_wrong_term_on_a_sentence(scene):
    out = scene.flag("TIP_FROST", "霜蚀点", suggestion="Frost Node",
                     note="it is a map node, not a score")
    flag = out["flag"]
    assert (flag["term"], flag["in_glossary"], flag["current"],
            flag["suggestion"], flag["status"]) == (
        "霜蚀点", True, "Frost Point", "Frost Node", "open")
    assert flag["keys"] == ["TIP_FROST"] and flag["source"] == SOURCE["TIP_FROST"]
    seg = scene.segment(scene.sentence, SOURCE["TIP_FROST"])
    listed = scene.client.get(f"/pe/segments/{seg['id']}/glossary-flags").json()
    assert [f["id"] for f in listed] == [flag["id"]]
    # Flagging it again on the same string updates the flag.
    again = scene.flag("TIP_FROST", "霜蚀点", suggestion="Frost Nexus")
    assert again["flag"]["id"] == flag["id"]
    assert [f["suggestion"] for f in scene.flags()] == ["Frost Nexus"]


def test_a_term_the_glossary_lacks_needs_a_suggestion(scene):
    refused = scene.flag("DLG_MOON", "血月", expect=422)
    assert "not in the glossary" in refused["detail"]
    flag = scene.flag("DLG_MOON", "血月", suggestion="Blood Moon")["flag"]
    assert flag["in_glossary"] is False and flag["current"] == ""


def test_what_a_flag_is_refused_for(scene):
    assert "not in this string" in scene.flag(
        "UI_START", "霜蚀点", expect=422, note="x")["detail"]
    assert "say what is wrong" in scene.flag(
        "TIP_FROST", "霜蚀点", expect=422)["detail"]
    gsid = scene.open("glossary")
    seg = scene.segments(gsid)[0]
    r = scene.client.post(f"/pe/segments/{seg['id']}/glossary-flags",
                          json={"term": seg["source"], "note": "x"})
    assert r.status_code == 409


def test_contractors_may_flag_on_their_strings():
    from orbit8.server.app import CONTRACTOR_ROUTES
    assert ("POST", "/pe/segments/{segment_id}/glossary-flags") in CONTRACTOR_ROUTES
    assert ("GET", "/pe/segments/{segment_id}/glossary-flags") in CONTRACTOR_ROUTES
    assert not any("/jobs/{job_id}/glossary-flags" in path
                   for _m, path in CONTRACTOR_ROUTES)


# ---------------------------------------------- the glossary session

def test_a_glossary_session_carries_the_flags(scene):
    scene.flag("TIP_FROST", "霜蚀点", suggestion="Frost Node",
               note="a map node")
    scene.flag("DLG_MOON", "血月", suggestion="Blood Moon")
    gsid = scene.open("glossary")
    segs = {s["source"]: s for s in scene.segments(gsid)}
    frost = segs["霜蚀点"]
    finding = frost["findings"][-1]
    assert finding["bug_type"] == "glossary_flagged"
    assert finding["suggested_fix"] == "Frost Node"
    assert "TIP_FROST" in finding["message"] and "a map node" in finding["message"]
    assert frost["target"] == "Frost Point"          # nothing applied
    assert not any(f["bug_type"] == "glossary_flagged"
                   for f in segs["狼人"]["findings"])
    moon = segs["血月"]                                  # missing → added
    assert moon["added"] and moon["target"] == "Blood Moon"
    assert all(f["in_session"] for f in scene.flags())
    # A second session does not pick the same flags up again.
    other = scene.open("glossary")
    assert not any(f["bug_type"] == "glossary_flagged"
                   for s in scene.segments(other) for f in s["findings"])


def test_flagged_only_makes_a_session_of_just_those_terms(scene):
    assert "no open glossary flags" in scene.open(
        "glossary", expect=409, flagged_only=True)["detail"]
    scene.flag("TIP_FROST", "霜蚀点", suggestion="Frost Node")
    scene.flag("DLG_MOON", "血月", suggestion="Blood Moon")
    gsid = scene.open("glossary", flagged_only=True)
    assert sorted(s["source"] for s in scene.segments(gsid)) == ["血月", "霜蚀点"]
    session = scene.client.get(f"/pe/sessions/{gsid}").json()
    assert "flagged terms" in session["title"]
    assert session["segment_count"] == 2


def test_writing_the_session_back_resolves_its_flags(scene):
    scene.flag("TIP_FROST", "霜蚀点", suggestion="Frost Node")
    scene.flag("DLG_MOON", "血月", suggestion="Blood Moon")
    gsid = scene.open("glossary", flagged_only=True)
    segs = {s["source"]: s for s in scene.segments(gsid)}
    scene.save(segs["霜蚀点"], "Frost Node", "confirmed")
    scene.save(segs["血月"], "Blood Moon", "confirmed")
    wb = scene.approve(gsid)
    assert wb["flags_resolved"] == 2 and wb["version"] == 2
    resolved = {f["term"]: f for f in scene.flags()}
    assert resolved["霜蚀点"]["resolution"] == "changed"
    assert resolved["血月"]["resolution"] == "added"
    assert all(f["status"] == "resolved" for f in resolved.values())
    terms = scene.job._glossary("en").locked_map()
    assert terms["霜蚀点"] == "Frost Node" and terms["血月"] == "Blood Moon"


def test_a_dismissed_flag_is_not_picked_up(scene):
    flag = scene.flag("TIP_FROST", "霜蚀点", note="maybe wrong?")["flag"]
    url = f"/jobs/{scene.job.job_id}/glossary-flags/{flag['id']}"
    r = scene.client.patch(url, json={"status": "dismissed"})
    assert r.status_code == 200 and r.json()["status"] == "dismissed"
    assert scene.open("glossary", expect=409, flagged_only=True)
    assert scene.client.patch(url, json={"status": "open"}).json()["status"] == "open"
    assert scene.client.patch(url, json={"status": "resolved"}).status_code == 409
    assert scene.client.patch(
        f"/jobs/{scene.job.job_id}/glossary-flags/nope",
        json={"status": "dismissed"}).status_code == 404


# ------------------------------------------------------------- units

def test_a_skipped_term_stays_open_for_the_next_session():
    flags = [{"id": "a", "term": "霜蚀点", "status": "open", "session_id": "s1"},
             {"id": "b", "term": "狼人", "status": "open", "session_id": "s1"}]

    class FakeJob:
        class store:
            job_dir = None

    data = {"version": 1, "flags": flags}
    orig_read, orig_write = glossary_flags._read, glossary_flags._write
    glossary_flags._read = lambda job: data
    glossary_flags._write = lambda job, d: None
    try:
        n = glossary_flags.resolve(FakeJob, "s1", [
            {"term": "霜蚀点", "status": "confirmed", "target": "Frost Node",
             "snapshot": "Frost Point"},
            {"term": "狼人", "status": "confirmed", "target": "Wolf",
             "snapshot": "Werewolf"}], skipped=["狼人"], by="lead")
    finally:
        glossary_flags._read, glossary_flags._write = orig_read, orig_write
    assert n == 1
    assert flags[0]["status"] == "resolved" and flags[0]["resolution"] == "changed"
    assert flags[1]["status"] == "open" and flags[1]["session_id"] is None


def test_a_flag_held_by_a_closed_or_deleted_session_is_free_again():
    flag = {"id": "a", "term": "x", "status": "open", "session_id": "gone",
            "locale": "en"}

    class FakeJob:
        pass

    orig = glossary_flags.load
    glossary_flags.load = lambda job, locale=None, status=None: [flag]
    try:
        assert glossary_flags.pending(FakeJob, "en", lambda sid: True) == []
        assert glossary_flags.pending(FakeJob, "en", lambda sid: False) == [flag]
    finally:
        glossary_flags.load = orig
