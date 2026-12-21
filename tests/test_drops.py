"""#125 PR 1: a new version of a job's sources, compared with what the job
has, reviewed by a person before any work. Day 0 the client sends 90%,
day 30 99% (strings added, edited, deleted), day 45 the rest."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from orbit8 import drops as dr
from orbit8.controller import Job
from orbit8.review import ReviewError
from orbit8.schemas import IntakeBrief, SourceString

pytest.importorskip("fastapi")

LEAD = ("lead", "pw1")

DAY0 = {"MENU_START": "开始游戏", "MENU_QUIT": "退出", "TIP_01": "按住空格跳跃",
        "TIP_02": "收集金币可以升级", "NPC_HELLO": "你好，旅行者"}
DAY30 = {"MENU_START": "开始游戏", "MENU_QUIT": "退出游戏",           # edited
         "TIP_01": "按住空格跳跃", "NPC_HELLO": "你好，旅行者",          # TIP_02 gone
         "MENU_OPTIONS": "设置", "TIP_03": "按E键与人物交谈"}           # new
DAY45 = {**DAY30, "TIP_02": "收集金币可以升级", "CREDITS": "制作人员"}  # back + new


def S(key, text, context=None):
    return SourceString(key=key, text=text, context=context)


def records(d):
    return [S(k, v) for k, v in d.items()]


# ------------------------------------------------------------- the diff

def test_buckets_by_key():
    out = dr.diff(records(DAY0), records(DAY30))
    keys = {b: sorted(e["key"] for e in out[b]) for b in dr.BUCKETS}
    assert keys == {"added": ["MENU_OPTIONS", "TIP_03"],
                    "changed": ["MENU_QUIT"], "removed": ["TIP_02"],
                    "returned": [], "renamed": [],
                    "unchanged": ["MENU_START", "NPC_HELLO", "TIP_01"]}
    edit = out["changed"][0]
    assert edit["old_text"] == "退出" and edit["text"] == "退出游戏"
    assert edit["delta_words"] == 2                      # 游 戏 added
    s = dr.summary(out)
    assert s["to_translate"] == 3 and s["words"]["added"] == 10


def test_returned_and_renamed():
    out = dr.diff(records(DAY30), records(DAY45),
                  retired={"TIP_02": "收集金币可以升级"})
    assert [e["key"] for e in out["returned"]] == ["TIP_02"]
    assert [e["key"] for e in out["added"]] == ["CREDITS"]
    moved = dr.diff([S("OLD_KEY", "制作人员")], [S("NEW_KEY", "制作人员")])
    assert moved["renamed"][0]["old_key"] == "OLD_KEY"
    assert not moved["added"] and not moved["removed"]


def test_hashed_keys_edited_in_place_are_changed_not_added_and_removed():
    road, help_ = "Build roads between flags to move", "help.lua:12"
    old = [S("po:aaaaaaaaaaaa", f"{road} wares.", help_),
           S("po:bbbbbbbbbbbb", "Quit", "menu.lua:3")]
    new = [S("po:cccccccccccc", f"{road} your wares.", help_),
           S("po:dddddddddddd", "Exit to desktop", "menu.lua:3")]
    out = dr.diff(old, new)
    assert [(e["old_key"], e["key"]) for e in out["changed"]] == [
        ("po:aaaaaaaaaaaa", "po:cccccccccccc")]
    # too different to be the same string: added and removed
    assert [e["key"] for e in out["added"]] == ["po:dddddddddddd"]
    assert [e["key"] for e in out["removed"]] == ["po:bbbbbbbbbbbb"]
    # keys with a name are never paired by similarity
    named = dr.diff([S("A", "Build roads now")], [S("B", "Build roads now!")])
    assert named["added"] and named["removed"] and not named["changed"]


def test_a_person_can_pair_and_unpair():
    old, new = [S("A", "Quit")], [S("B", "Exit to desktop")]
    paired = dr.diff(old, new, forced={"B": {"pair_with": "A", "as": "changed"}})
    assert paired["changed"][0]["old_key"] == "A" and paired["changed"][0]["by_person"]
    assert not paired["removed"]
    split = dr.diff([S("A", "Same")], [S("B", "Same")], forced={"B": {"as": "added"}})
    assert split["added"] and split["removed"] and not split["renamed"]


def test_ids_follow_text_not_position(tmp_path):
    job = _ingested(tmp_path)
    before = {u.text: u.uid for u in job._uniques()}
    ids = dr.stable_uids(job, ["新的一行"] + list(DAY0.values()))
    assert all(ids[t] == before[t] for t in DAY0.values())
    assert ids["新的一行"] == f"u{len(before):04d}"


# ------------------------------------------------------------- the flow

def _ingested(tmp_path: Path, name="strings.json") -> Job:
    src = tmp_path / name
    src.write_text(json.dumps(DAY0, ensure_ascii=False), encoding="utf-8")
    job = Job.init(tmp_path / "jobs", "drops", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["en"]),
        source_files=[str(src)])
    for _ in range(10):
        if job.store.exists(1, "strings"):
            break
        if job.derive().gate == "G0":
            job.approve("G0", by="pm")
            continue
        job.next_step(None, dry_run=True)
    assert job.store.exists(1, "strings")
    return job


@pytest.fixture
def api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.setenv("ORBIT8_BASIC_AUTH", "lead:pw1")
    job = _ingested(tmp_path)
    client = TestClient(create_app(jobs_root=tmp_path / "jobs",
                                   runner=JobRunner(tmp_path / "jobs",
                                                    dry_run=True)))
    return client, job


def _upload(client, job, data, name="strings.json", note=""):
    return client.post(f"/jobs/{job.job_id}/drops", auth=LEAD, data={"note": note},
                       files={"files": (name, io.BytesIO(json.dumps(
                           data, ensure_ascii=False).encode("utf-8")))})


def test_day_30_is_compared_and_waits_for_a_person(api):
    client, job = api
    made = _upload(client, job, DAY30, note="99% version")
    assert made.status_code == 201, made.text
    body = made.json()
    assert [d["n"] for d in body["drops"]] == [1, 2]
    assert body["drops"][0]["baseline"]
    opened = body["open"]
    assert opened["n"] == 2 and opened["note"] == "99% version"
    assert opened["summary"]["counts"] == {"added": 2, "changed": 1, "removed": 1,
                                           "returned": 0, "renamed": 0,
                                           "unchanged": 3}
    assert opened["review"]["state"] == "pending" and not body["can_receive"]
    assert opened["samples"]["changed"][0]["old_text"] == "退出"
    # the job's strings are untouched
    strings = job.store.read(1, "strings", dr.SourceBatch).records
    assert {r.key for r in strings} == set(DAY0)
    # one at a time
    assert _upload(client, job, DAY45).status_code == 409
    # every entry of a bucket
    every = client.get(f"/jobs/{job.job_id}/drops/2/added", auth=LEAD).json()
    assert sorted(e["key"] for e in every) == ["MENU_OPTIONS", "TIP_03"]


def test_a_correction_repairs_and_is_recorded_then_confirm(api):
    client, job = api
    _upload(client, job, {**DAY30, "TIP_02B": "收集金币来升级"})
    body = client.put(f"/jobs/{job.job_id}/drops/2/correct", auth=LEAD, json={
        "note": "TIP_02 was renamed TIP_02B and reworded",
        "pairs": [{"key": "TIP_02B", "as": "changed", "pair_with": "TIP_02"}]}).json()
    c = body["open"]["summary"]["counts"]
    assert (c["removed"], c["changed"], c["added"]) == (0, 2, 2)
    review = body["open"]["review"]
    assert review["corrections"][0]["note"] == "TIP_02 was renamed TIP_02B and reworded"
    assert review["corrections"][0]["by"] == "lead"
    done = client.put(f"/jobs/{job.job_id}/drops/2/confirm", auth=LEAD).json()
    # this job has not reviewed its first translations: version 2 waits
    assert done["open"] is None and not done["can_receive"]
    assert done["waiting"]["n"] == 2 and "G3" in done["waiting"]["why"]
    assert done["drops"][1]["review"]["state"] == "confirmed"
    assert done["drops"][1]["review"]["decided_by"] == "lead"
    with pytest.raises(ReviewError):
        dr.correct(job, 2, by="x", note="too late")


def test_a_file_that_cannot_be_read_blocks_confirmation(api):
    client, job = api
    made = client.post(f"/jobs/{job.job_id}/drops", auth=LEAD, files={
        "files": ("strings.json", io.BytesIO(b"{not json"))}).json()
    opened = made["open"]
    assert opened["files"][0]["status"] == "error"
    assert opened["review"]["blockers"]
    assert client.put(f"/jobs/{job.job_id}/drops/2/confirm",
                      auth=LEAD).status_code == 409
    # discard it, and the next version can come
    gone = client.delete(f"/jobs/{job.job_id}/drops/2", auth=LEAD).json()
    assert gone["can_receive"] and gone["drops"][1]["review"]["state"] == "discarded"
    assert _upload(client, job, DAY30).json()["open"]["n"] == 3


def test_before_ingest_new_files_go_to_source_files(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.setenv("ORBIT8_BASIC_AUTH", "lead:pw1")
    src = tmp_path / "s.json"
    src.write_text(json.dumps(DAY0, ensure_ascii=False), encoding="utf-8")
    job = Job.init(tmp_path / "jobs", "early", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["en"]), source_files=[str(src)])
    client = TestClient(create_app(jobs_root=tmp_path / "jobs",
                                   runner=JobRunner(tmp_path / "jobs", dry_run=True)))
    assert _upload(client, job, DAY30).status_code == 409


def test_the_chat_knows_a_drop_waits_and_can_confirm_it(api):
    from orbit8 import actions
    client, job = api
    _upload(client, job, DAY30)
    text = actions.describe("confirm_drop", job, {})
    assert text.startswith("Confirm what changed in source version 2: "
                           "2 added, 1 changed")
    from orbit8.orchestrator import ChatOrchestrator
    chat = ChatOrchestrator(job, provider=None, operator="t", dry_run=True)
    facts = chat._job_facts()
    assert "drop 2) waits for review" in facts
