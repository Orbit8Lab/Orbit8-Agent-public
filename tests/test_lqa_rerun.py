"""#80: run LQA again on post-edited text, any time after translation,
always ending in a bug report — without touching approvals or statuses."""
from __future__ import annotations

import json

import openpyxl
import pytest

from orbit8 import lqa_rerun
from orbit8.schemas import DomainLabels, LQAReport

from test_pe_write_back import SOURCE, _decide_and_approve, _session, _walk
from orbit8.controller import Job
from orbit8.pe.store import PEStore
from orbit8.schemas import IntakeBrief


@pytest.fixture()
def job(tmp_path):
    source = tmp_path / "strings.json"
    source.write_text(json.dumps(SOURCE, ensure_ascii=False), encoding="utf-8")
    intake = IntakeBrief(game="ExampleGame", source_lang="zh",
                         target_locales=["ko"], client_lang="zh-CN")
    return Job.init(tmp_path / "jobs", "wb-ko", intake=intake,
                    source_files=[str(source)], pilot_size=2)


@pytest.fixture()
def store(tmp_path):
    return PEStore(tmp_path / "pe" / "pe.db")


def _post_edit(job, store, target, second="종료"):
    session = _session(job, store)
    items = _decide_and_approve(store, session, [("confirmed", target),
                                                 ("confirmed", second)])
    job.apply_post_edits("ko", store.decided(session["id"]), by="lead",
                         session_id=session["id"])
    return items


def test_rerun_on_post_edited_strings_after_g3(job, store):
    _walk(job, "G3")
    items = _post_edit(job, store, "开始游戏开始游戏 시작")  # Chinese left in
    lqa_rerun.rerun_lqa(job, "ko", scope="post-edited", today="20261114")
    job.approve("G3", by="pm")
    statuses = {r["uid"]: r["status"] for r in job._run_db("ko").all_segments()}

    result = lqa_rerun.rerun_lqa(job, "ko", scope="post-edited",
                                 today="20261114")
    assert result["checked"] == 2                     # the two post-edited
    assert result["attempt"] >= 2                     # a new attempt
    assert result["segments_total"] >= 4
    assert result["flagged_strings"] >= 1             # the broken edit
    report = job.store.read(5, "lqa_report.ko", LQAReport,
                            attempt=result["attempt"])
    assert {i.uid for i in report.items} <= {items[0]["uid"], items[1]["uid"]}
    # nothing about the job's state moved
    assert {r["uid"]: r["status"] for r in
            job._run_db("ko").all_segments()} == statuses
    assert job.approved("G3")
    # the client files exist and are listed
    wb = openpyxl.load_workbook(result["xlsx"])
    assert wb.active.max_row >= 2
    summary = open(result["summary"], encoding="utf-8").read()
    assert f"**2** of {result['segments_total']} translated" in summary
    manifest = json.loads((job.store.job_dir / "outputs.json").read_text())
    assert {e["tool"] for e in manifest} >= {"lqa_rerun"}


def test_zero_findings_still_writes_the_bug_report(job, store):
    _walk(job, "G3")
    # Dry-run MT is a "[ko]原文" stub that LQA rightly flags; clean
    # human edits are what a zero-finding run looks like.
    _post_edit(job, store, "게임 시작", second="나가기")
    result = lqa_rerun.rerun_lqa(job, "ko", scope="post-edited",
                                 today="20261114")
    assert result["findings_total"] == 0
    assert result["xlsx"].endswith(".xlsx") and result["summary"]
    assert openpyxl.load_workbook(result["xlsx"])


def test_rerun_before_g3_does_not_send_the_pipeline_back(job, store):
    _walk(job, "G3")
    before = job.derive()
    lqa_rerun.rerun_lqa(job, "ko", scope="all", today="20261114")
    after = job.derive()
    assert (after.phase, after.gate) == (before.phase, before.gate) == (
        before.phase, "G3")


def test_reclassify_first_keeps_the_previous_labels(job, store):
    _walk(job, "G3")
    lqa_rerun.rerun_lqa(job, "ko", scope="all", reclassify_first=True,
                        provider=None, today="20261114")
    kept = list(job.store.stage_dir(2).glob("domain_labels.20*.json"))
    assert len(kept) == 1
    labels = job.store.read(2, "domain_labels", DomainLabels)
    assert all(i.source for i in labels.items)


def test_scope_and_locale_errors(job, store):
    _walk(job, "G3")
    with pytest.raises(ValueError, match="no ko strings match"):
        lqa_rerun.rerun_lqa(job, "ko", scope="post-edited")
    with pytest.raises(ValueError, match="not a target locale"):
        lqa_rerun.rerun_lqa(job, "ja")
    with pytest.raises(ValueError, match="unknown scope"):
        lqa_rerun.scope_uids(job._run_db("ko"), "everything")


# --------------------------------------------------------------------- API

@pytest.fixture
def api(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.delenv("ORBIT8_PE_LEADS", raising=False)
    runner = JobRunner(tmp_path / "jobs", dry_run=True)
    return TestClient(create_app(jobs_root=tmp_path / "jobs", runner=runner)), runner


def test_api_runs_in_the_background_and_reports(api, tmp_path):
    client, runner = api
    from orbit8.controller import Job
    from orbit8.pe.store import PEStore
    import shutil
    # build the job in the API's jobs root, from the dry-run fixture flow
    from test_pe_write_back import SOURCE
    from orbit8.schemas import IntakeBrief
    src = tmp_path / "s.json"
    src.write_text(json.dumps(SOURCE, ensure_ascii=False), encoding="utf-8")
    j = Job.init(tmp_path / "jobs", "api-ko", intake=IntakeBrief(
        game="ExampleGame", source_lang="zh", target_locales=["ko"]),
        source_files=[str(src)], pilot_size=2)
    _walk(j, "G3")
    pe = PEStore(tmp_path / "pe" / "pe.db")
    _post_edit(j, pe, "수정됨")

    assert client.post("/jobs/api-ko/lqa/rerun",
                       json={"locale": "ja"}).status_code == 422
    r = client.post("/jobs/api-ko/lqa/rerun",
                    json={"locale": "ko", "scope": "post-edited"})
    assert r.status_code == 202, r.text
    runner.join("api-ko", timeout=30)
    detail = client.get("/jobs/api-ko").json()
    result = detail["progress"]["result"]
    assert result["checked"] == 2 and result["xlsx"].endswith(".xlsx")
    shutil.rmtree(tmp_path / "30-deliverables", ignore_errors=True)


def test_api_lead_only(api, monkeypatch):
    client, _ = api
    from orbit8.server import action_http
    monkeypatch.setattr(action_http, "is_lead", lambda user: False)
    assert client.post("/jobs/x/lqa/rerun",
                       json={"locale": "ko"}).status_code in (403, 404)


# ------------------------------------------------- #85: after post-editing

def test_write_back_makes_lqa_due_and_a_run_clears_it(job, store):
    _walk(job, "G3")
    _post_edit(job, store, "게임 시작")
    pending = job.post_edit_lqa_pending()
    assert set(pending) == {"ko"} and pending["ko"]["applied"] == 2
    result = lqa_rerun.rerun_lqa(job, "ko", scope="all", today="20261114")
    assert job.post_edit_lqa_pending() == {}
    state = json.loads((job.store.job_dir / "post_edit_lqa.json").read_text())
    assert state["ko"]["attempt"] == result["attempt"]


def test_an_all_rejected_session_does_not_need_lqa(job, store):
    _walk(job, "G3")
    session = _session(job, store)
    _decide_and_approve(store, session, [])          # everything rejected
    job.apply_post_edits("ko", store.decided(session["id"]), by="lead",
                         session_id=session["id"])
    assert job.post_edit_lqa_pending() == {}


def test_auto_run_reclassifies_jobs_that_were_never_classified(job, store):
    from orbit8.schemas import Domain, DomainLabelItem
    _walk(job, "G3")
    labels = job.store.read(2, "domain_labels", DomainLabels)
    job.store.write(2, "domain_labels", DomainLabels(items=[
        DomainLabelItem(key=i.key, domain=Domain.UI, confidence=0.5)
        for i in labels.items]), produced_by="old classifier")
    assert job.unclassified_share() == 1.0
