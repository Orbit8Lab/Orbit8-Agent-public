"""#91: find what a step missed, per string, and fix only that."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from orbit8 import gaps as gp
from orbit8 import source_analysis as sa
from orbit8.classify import _classify_resilient, classify_batch
from orbit8.controller import Job
from orbit8.lqa_rerun import rerun_lqa
from orbit8.pe.store import PEStore
from orbit8.schemas import Domain, DomainLabelItem, DomainLabels, IntakeBrief

from test_classifier_lqa_scope import Classifier
from test_pe_write_back import SOURCE, _decide_and_approve, _session, _walk


@pytest.fixture()
def job(tmp_path: Path) -> Job:
    src = tmp_path / "s.json"
    src.write_text(json.dumps(SOURCE, ensure_ascii=False), encoding="utf-8")
    return Job.init(tmp_path / "jobs", "gaps-ko", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["ko"]),
        source_files=[str(src)], pilot_size=2)


@pytest.fixture()
def store(tmp_path: Path) -> PEStore:
    return PEStore(tmp_path / "pe" / "pe.db")


# ------------------------------------------------- retry, then split

class Poisoned(Classifier):
    """Fails any batch that contains the key POISON."""
    def complete(self, system, user, **kw):
        if "domain label" in system:
            keys = re.search(r"exactly these keys, once each: (.*)$", user,
                             re.S).group(1)
            if "POISON" in keys:
                self.calls += 1
                raise RuntimeError("malformed answer")
        return super().complete(system, user, **kw)


def test_a_bad_string_costs_a_few_strings_not_the_batch():
    entries = [(f"K{i:02d}", f"text {i}", "") for i in range(39)] + [
        ("POISON", "bad", "")]
    labels = classify_batch(entries, provider=Poisoned("dialogue"),
                            batch_size=40)
    lost = [k for k, lab in labels.items() if lab.source == "fallback"]
    assert "POISON" in lost and len(lost) <= 5      # was all 40


def test_resilient_reports_what_still_failed():
    def always(_p, chunk):
        raise RuntimeError("down")
    items, failed, err = _classify_resilient(always, None,
                                             [("a", "x"), ("b", "y")])
    assert items == [] and len(failed) == 2 and "down" in err


# ------------------------------------------------------ gaps

def _fallback_labels(job, n=2):
    labels = job.store.read(2, "domain_labels", DomainLabels)
    items = [DomainLabelItem(key=i.key, domain=Domain.UI, confidence=0.5,
                             source="fallback") if k < n else i
             for k, i in enumerate(labels.items)]
    job.store.write(2, "domain_labels", DomainLabels(items=items),
                    produced_by="test")
    return [i.key for i in items[:n]]


def test_gaps_after_a_dry_run_pipeline(job, store):
    _walk(job, "G3")
    found = {(g["kind"], g["locale"]): g for g in gp.compute(job)}
    # a dry run has no AI: LQA was mechanical only for every string
    unreviewed = found[("lqa_unreviewed", "ko")]
    assert unreviewed["count"] == 4 and unreviewed["stage"] == "LQA"
    assert unreviewed["ai_calls"] == 1 and unreviewed["sample"]
    assert ("unclassified", None) not in found
    # strings left on the fallback label show up job-wide
    stuck = _fallback_labels(job)
    found = {(g["kind"], g["locale"]): g for g in gp.compute(job)}
    assert found[("unclassified", None)]["count"] == 2
    assert gp.fix_uids(job, "unclassified") == sorted(stuck)


def test_an_edit_after_review_is_stale_and_g3_unedited_is_pe_skipped(job, store):
    _walk(job, "G3")
    run_db = job._run_db("ko")
    rows = run_db.all_segments()
    run_db.mark_lqa([r["uid"] for r in rows], attempt=1, state="reviewed")
    session = _session(job, store)
    _decide_and_approve(store, session, [("confirmed", "사람이 고침")])
    job.apply_post_edits("ko", store.decided(session["id"]), by="lead",
                         session_id=session["id"])
    stale = gp.fix_uids(job, "lqa_stale", "ko")
    assert len(stale) == 1
    rerun_lqa(job, "ko", scope="all", uids=stale, today="20261115")
    assert gp.fix_uids(job, "lqa_stale", "ko") == []      # reviewed again
    job.approve("G3", by="pm")
    skipped = gp.fix_uids(job, "pe_skipped", "ko")
    assert skipped and all(job._run_db("ko").get(u)["status"] == "accepted"
                           for u in skipped)


def test_reclassify_only_these_strings_keeps_people_and_others(job):
    _walk(job, "G1")
    stuck = _fallback_labels(job, n=3)
    labels = job.store.read(2, "domain_labels", DomainLabels)
    items = list(labels.items)
    items[2] = DomainLabelItem(key=items[2].key, domain=Domain.MAP,
                               confidence=1.0, source="human")
    job.store.write(2, "domain_labels", DomainLabels(items=items),
                    produced_by="test")
    result = sa.reclassify_uids(job, stuck, Classifier("item_desc"),
                                by="eva")
    assert result == {"asked": 2, "relabelled": 2, "still_unclassified": 0,
                      "kept": 1}
    after = {i.key: i for i in
             job.store.read(2, "domain_labels", DomainLabels).items}
    assert after[stuck[0]].domain == Domain.ITEM_DESC
    assert after[stuck[0]].source == "llm"
    assert after[stuck[2]].source == "human"               # untouched
    assert sa.corrections(job)[-1]["type"] == "AI re-classification"


def test_backfill_trusts_a_full_clean_report_only(job):
    _walk(job, "G3")
    run_db = job._run_db("ko")
    # The dry-run report has t3_errors=[] but was deterministic: it was
    # recorded per string as mechanical_only, so no backfill happens.
    assert set(c["state"] for c in run_db.lqa_coverage().values()) == {
        "mechanical_only"}


# --------------------------------------------------------------- API

@pytest.fixture
def api(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.delenv("ORBIT8_PE_LEADS", raising=False)
    runner = JobRunner(tmp_path / "jobs",
                       provider_factory=lambda loc: Classifier("system"))
    client = TestClient(create_app(jobs_root=tmp_path / "jobs",
                                   runner=runner))
    src = tmp_path / "s.json"
    src.write_text(json.dumps(SOURCE, ensure_ascii=False), encoding="utf-8")
    j = Job.init(tmp_path / "jobs", "gaps-api", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["ko"]),
        source_files=[str(src)], pilot_size=2)
    _walk(j, "G3")
    return client, runner, j


def test_api_stages_and_fix_unclassified(api):
    client, runner, job = api
    stuck = _fallback_labels(job)
    view = client.get(f"/jobs/{job.job_id}/stages").json()
    kinds = {g["kind"] for g in view["gaps"]}
    assert {"unclassified", "lqa_unreviewed"} <= kinds
    assert view["facts"]["CONTEXT"]["by_source"]["fallback"] == 2
    assert view["facts"]["LQA"]["locales"]["ko"]["checked"] >= 1
    r = client.post(f"/jobs/{job.job_id}/gaps/fix",
                    json={"kind": "unclassified"})
    assert r.status_code == 202, r.text
    runner.join(job.job_id, 10)
    after = {i.key: i for i in
             job.store.read(2, "domain_labels", DomainLabels).items}
    assert all(after[u].source == "llm" for u in stuck)
    assert client.post(f"/jobs/{job.job_id}/gaps/fix",
                       json={"kind": "unclassified"}).status_code == 409
    # a one-language job needs no locale; nothing is stale here
    assert client.post(f"/jobs/{job.job_id}/gaps/fix",
                       json={"kind": "lqa_stale"}).status_code == 409
    assert client.post(f"/jobs/{job.job_id}/gaps/fix",
                       json={"kind": "nope"}).status_code == 422


def test_api_fix_pe_skipped_opens_a_session_with_just_those(api):
    client, _runner, job = api
    job.approve("G3", by="pm")
    uids = gp.fix_uids(job, "pe_skipped", "ko")
    r = client.post(f"/jobs/{job.job_id}/gaps/fix",
                    json={"kind": "pe_skipped", "locale": "ko"}).json()
    assert r["count"] == len(uids) and r["session_id"]


def test_api_source_analysis_reclassify_selection(api):
    client, runner, job = api
    stuck = _fallback_labels(job, n=2)
    r = client.post(f"/jobs/{job.job_id}/source-analysis/reclassify",
                    json={"selection": {"source": "fallback"}})
    assert r.status_code == 202 and r.json()["count"] == 2
    runner.join(job.job_id, 10)
    after = {i.key: i for i in
             job.store.read(2, "domain_labels", DomainLabels).items}
    assert {after[u].domain for u in stuck} == {Domain.SYSTEM}
    assert client.post(f"/jobs/{job.job_id}/source-analysis/reclassify",
                       json={"selection": {}}).status_code == 422
