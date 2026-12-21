"""#125 PR 2: a confirmed new version of the sources applies, and the
pipeline runs again on its difference only, through every gate after G0.
Day 0 the client sends 90% (delivered), day 30 99%, day 45 the rest."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from orbit8 import drop_apply as da
from orbit8 import drops as dr
from orbit8.controller import Job
from orbit8.schemas import DomainLabels, IntakeBrief, SourceBatch

DAY0 = {"MENU_START": "开始游戏", "MENU_QUIT": "退出", "TIP_01": "按住空格跳跃",
        "TIP_02": "收集金币可以升级", "NPC_HELLO": "你好，旅行者"}
DAY30 = {"MENU_START": "开始游戏", "MENU_QUIT": "退出游戏",           # edited
         "TIP_01": "按住空格跳跃", "NPC_HELLO": "你好，旅行者",          # TIP_02 gone
         "MENU_OPTIONS": "设置", "TIP_03": "按E键与人物交谈"}           # new
DAY45 = {**DAY30, "TIP_02": "收集金币可以升级", "CREDITS": "制作人员"}  # back + new

LOCALES = ["en", "ja"]


def _job(tmp_path: Path, files=None, review=False) -> Job:
    files = files or {"strings.json": DAY0}
    paths = []
    for name, data in files.items():
        path = tmp_path / "upload" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        paths.append(str(path))
    return Job.init(tmp_path / "jobs", "drops", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=LOCALES),
        source_files=paths, source_review=review)


def advance(job: Job, *, approve=(), limit=120):
    """Dry-run the pipeline, approving the gates in `approve` as they come.
    Returns (where it stopped, the gates approved on the way)."""
    seen = []
    for _ in range(limit):
        stage = job.derive()
        if stage.phase == "INCREMENTAL":
            return "done", seen
        if stage.gate:
            if stage.gate not in approve:
                return stage.gate, seen
            job.approve(stage.gate, by="pm")
            seen.append(stage.gate)
            continue
        job.next_step(None, dry_run=True)
    raise AssertionError(f"stuck at {job.derive()}")


ALL = ("G0", "SA", "G1", "G2", "G3", "G4", "G5")


def send(job: Job, files: dict, *, by="lead") -> int:
    """A new version of the sources, received and confirmed."""
    n = dr.next_number(job)
    paths = []
    for name, data in files.items():
        path = dr.files_dir(job, n) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        paths.append(path)
    dr.receive(job, paths, by=by, n=n)
    dr.confirm(job, n, by=by)
    return n


def rows(job: Job, locale="en"):
    return {r["uid"]: r for r in job._run_db(locale).all_segments()}


def by_text(job: Job, locale="en"):
    return {r["text"]: r for r in rows(job, locale).values()}


def delivered(job: Job, locale="en"):
    path = job.store.stage_dir(7) / f"translated.{locale}.jsonl"
    return {json.loads(line)["key"] for line in
            path.read_text(encoding="utf-8").splitlines()}


@pytest.fixture
def day0(tmp_path):
    job = _job(tmp_path)
    assert advance(job, approve=ALL)[0] == "done"
    return job


def test_day_30_applies_and_every_gate_after_g0_runs_again(day0):
    job = day0
    before = by_text(job)
    n = send(job, {"strings.json": DAY30})
    assert job.derive().phase == "INGEST"
    assert "apply source version 2" in job.derive().action
    job.next_step(None, dry_run=True)              # applies it

    # strings: the version's, with ids that follow text
    keys = {r.key for r in job.store.read(1, "strings", SourceBatch).records}
    assert keys == set(DAY30)
    now = by_text(job)
    for text in ("开始游戏", "按住空格跳跃", "你好，旅行者"):
        kept, was = now[text], before[text]
        assert (kept["uid"], kept["target"], kept["status"]) == (
            was["uid"], was["target"], "accepted")
    # removed: retired, whole, out of the translations
    assert "收集金币可以升级" not in now
    retired = job._run_db("en").retired()
    assert {r["text"]: r["target"] for r in retired} == {
        t: before[t]["target"] for t in ("收集金币可以升级", "退出")}
    # changed: pending, starting from the old translation
    edited = now["退出游戏"]
    assert edited["status"] == "pending"
    assert job._run_db("en").previous(edited["uid"]) == {
        "target": before["退出"]["target"],
        "resolution": before["退出"]["resolution"], "text": "退出"}
    assert now["设置"]["status"] == "pending"
    assert job.control["retired_strings"] == {"TIP_02": "收集金币可以升级"}
    # the round: G0 stands, the others are cleared and kept in history
    control = job.control
    assert list(control["approvals"]) == ["G0"]
    assert set(control["rounds"][0]["approvals"]) == set(ALL) - {"G0", "SA"}
    assert control["drop_round"]["n"] == n
    record = dr.applied(job, n)
    assert record["work_count"] == 3 and len(record["retired"]) == 2
    assert (job.store.job_dir / "snapshots").glob("drop-d02-*")

    where, gates = advance(job, approve=ALL)
    assert where == "done"
    assert gates == ["G1", "G2", "G3", "G4", "G5"]
    # only the difference was translated and reviewed
    for locale in LOCALES:
        new = by_text(job, locale)
        assert all(r["status"] == "accepted" for r in new.values())
        report = job._latest_lqa_report(locale)
        assert report.checked <= 3
    # the delivery is the whole current file, without retired strings
    assert delivered(job) == set(DAY30)
    manifest = json.loads((job.store.stage_dir(7) / "manifest.json")
                          .read_text(encoding="utf-8"))
    assert "source version 2" in manifest["payload"]["changelog"][0]
    # the glossary of version 2 is locked as the next version
    assert (job.store.stage_dir(3) / "glossary.v2.en.json").exists()
    # the outputs of the first version are kept
    previous = dr.drops_dir(job) / "d02" / "previous"
    assert (previous / "s7" / "manifest.json").exists()


def test_day_45_brings_a_retired_string_back_with_its_translation(day0):
    job = day0
    first = by_text(job)["收集金币可以升级"]
    send(job, {"strings.json": DAY30})
    advance(job, approve=ALL)
    n = send(job, {"strings.json": DAY45})
    diff = dr.diff_of(job, n)
    assert [e["key"] for e in diff["returned"]] == ["TIP_02"]
    job.next_step(None, dry_run=True)
    back = by_text(job)["收集金币可以升级"]
    assert (back["uid"], back["target"]) == (first["uid"], first["target"])
    record = dr.applied(job, n)
    assert record["returned"] == [first["uid"]] and len(record["new"]) == 1
    assert job.control["retired_strings"] == {}
    assert advance(job, approve=ALL) == ("done",
                                         ["G1", "G2", "G3", "G4", "G5"])
    assert delivered(job) == set(DAY45)


def test_a_version_waits_until_the_current_one_is_reviewed(tmp_path):
    job = _job(tmp_path)
    assert advance(job, approve=("G0", "G1"))[0] == "G2"
    n = send(job, {"strings.json": DAY30})
    assert "G3" in da.why_waiting(job)
    assert job.derive().gate == "G2"                # nothing jumps ahead
    assert dr.overview(job)["can_receive"] is False  # one version at a time
    where, gates = advance(job, approve=("G2", "G3"))
    # G3 approved: it applied next, ahead of G4, and the new round is at G1
    assert gates == ["G2", "G3"] and where == "G1"
    assert job.control["drop_round"]["n"] == n
    assert job.control["rounds"][0]["approvals"].keys() == {"G1", "G2", "G3"}


def test_a_version_of_one_file_keeps_the_others(tmp_path):
    other = {"ITEM_SWORD": "铁剑", "ITEM_SHIELD": "木盾"}
    job = _job(tmp_path, files={"strings.json": DAY0, "items.json": other})
    advance(job, approve=ALL)
    n = send(job, {"strings.json": DAY30})
    counts = dr.describe(job, n)["summary"]["counts"]
    assert counts["removed"] == 1                     # TIP_02 only
    job.next_step(None, dry_run=True)
    keys = {r.key for r in job.store.read(1, "strings", SourceBatch).records}
    assert keys == set(DAY30) | set(other)
    names = sorted(Path(p).name for p in job.control["source_files"])
    assert names == ["items.json", "strings.json"]
    assert any("drops/d02/files" in p for p in job.control["source_files"])


def test_the_source_review_and_new_terms_come_round_again(tmp_path):
    job = _job(tmp_path, review=True)
    advance(job, approve=ALL)
    send(job, {"strings.json": DAY30})
    where, gates = advance(job, approve=())
    assert where == "SA"
    assert "source version 2" in job.derive().detail
    assert job.store.exists(2, "source_report")
    labels = {i.key for i in
              job.store.read(2, "domain_labels", DomainLabels).items}
    assert labels == {u.uid for u in job._uniques()}
    job.approve("SA", by="pm")
    assert advance(job, approve=())[0] == "G1"


def test_an_approval_from_before_the_version_cannot_be_undone(day0):
    from orbit8.rewind import UndoRefused
    job = day0
    send(job, {"strings.json": DAY30})
    job.next_step(None, dry_run=True)
    with pytest.raises(UndoRefused, match="source version 2"):
        job.undo_preview("G0")
    advance(job, approve=("G1",))
    assert job.undo_preview("G1")["gate"] == "G1"


def test_the_chat_knows_which_version_the_job_is_on(day0):
    from orbit8.orchestrator import ChatOrchestrator
    job = day0
    send(job, {"strings.json": DAY30})
    chat = ChatOrchestrator(job, provider=None, operator="t", dry_run=True)
    assert "it applies as the pipeline's next step" in chat._job_facts()
    job.next_step(None, dry_run=True)
    facts = ChatOrchestrator(job, provider=None, operator="t",
                             dry_run=True)._job_facts()
    assert "this round is source version 2" in facts
    assert "3 new or changed strings to translate" in facts


def test_confirming_on_the_web_starts_the_work_on_the_difference(
        day0, tmp_path, monkeypatch):
    import io
    import time
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.setenv("ORBIT8_BASIC_AUTH", "lead:pw1")
    job = day0
    runner = JobRunner(tmp_path / "jobs", dry_run=True)
    client = TestClient(create_app(jobs_root=tmp_path / "jobs", runner=runner))
    auth = ("lead", "pw1")
    made = client.post(f"/jobs/{job.job_id}/drops", auth=auth, files={
        "files": ("strings.json", io.BytesIO(json.dumps(
            DAY30, ensure_ascii=False).encode("utf-8")))})
    assert made.status_code == 201, made.text
    done = client.put(f"/jobs/{job.job_id}/drops/2/confirm", auth=auth)
    assert done.status_code == 200, done.text
    for _ in range(200):
        if runner.state(job.job_id).status != "running":
            break
        time.sleep(0.05)
    assert job.derive().gate == "G1"
    body = client.get(f"/jobs/{job.job_id}/drops", auth=auth).json()
    assert body["round"]["n"] == 2 and body["waiting"] is None
    assert body["drops"][1]["applied"]["work_count"] == 3
    assert body["can_receive"]
