"""#81: G3 is refused while post-editing work is unsubmitted, and the
pending gate carries warnings about LQA coverage and unclassified strings.

Live case (#38): G3 was approved while the locale's MTPE session held
hundreds of confirmed strings that were never written back, and while LQA
had reviewed under a tenth of the translations."""
from __future__ import annotations

import json

import pytest

from orbit8.controller import ApprovalBlocked
from orbit8.schemas import DomainLabelItem, DomainLabels, Domain

from test_pe_write_back import SOURCE, _session, _walk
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


def _decide_all(store, session):
    """First string edited and confirmed, the rest rejected."""
    items = store.segments(session["id"], order="file", limit=500)["items"]
    for i, seg in enumerate(items):
        store.save(seg["id"], target="사람이 고친 번역" if i == 0 else seg["target"],
                   status="confirmed" if i == 0 else "rejected",
                   base_version=seg["version"], by="ed")


def test_g3_refused_while_a_pe_session_holds_unwritten_work(job, store):
    _walk(job, "G3")
    session = _session(job, store)
    _decide_all(store, session)
    blockers = job.gate_blockers("G3")
    assert len(blockers) == 1 and session["id"][:8] in blockers[0]
    with pytest.raises(ApprovalBlocked, match="not written back"):
        job.approve("G3", by="pm")
    # submitted is still not written back
    store.submit(session["id"], by="ed")
    with pytest.raises(ApprovalBlocked):
        job.approve("G3", by="pm")
    # approved + written back: G3 goes through
    store.approve(session["id"], by="lead")
    job.apply_post_edits("ko", store.decided(session["id"]), by="lead",
                         session_id=session["id"])
    # #85: the written-back text now waits for LQA
    assert any("LQA has not reviewed" in b for b in job.gate_blockers("G3"))
    from orbit8.lqa_rerun import rerun_lqa
    rerun_lqa(job, "ko", scope="post-edited", today="20261114")
    assert job.gate_blockers("G3") == []
    job.approve("G3", by="pm")
    assert job.approved("G3")


def test_an_untouched_session_does_not_block(job, store):
    _walk(job, "G3")
    _session(job, store)                        # opened, nothing decided
    assert job.gate_blockers("G3") == []


def test_g3_warns_on_low_lqa_coverage_and_unclassified_strings(job):
    _walk(job, "G3")
    assert job.gate_warnings("G2") == []
    # This dry-run job is rules-only: SOURCE keys are UI_/DLG_/ITEM_, so
    # everything is classified and LQA now covers MTPE strings too.
    assert job.gate_warnings("G3") == []
    labels = job.store.read(2, "domain_labels", DomainLabels)
    job.store.write(2, "domain_labels", DomainLabels(items=[
        DomainLabelItem(key=i.key, domain=Domain.UI, confidence=0.5,
                        source="fallback") for i in labels.items]),
        produced_by="test")
    report_attempt = job.store.find_attempt(5, "lqa_report.ko")
    from orbit8.schemas import LQAReport
    report = job.store.read(5, "lqa_report.ko", LQAReport,
                            attempt=report_attempt)
    job.store.write(5, "lqa_report.ko",
                    report.model_copy(update={"checked": 1,
                                              "segments_total": 4}),
                    produced_by="test", attempt=report_attempt)
    warnings = job.gate_warnings("G3")
    assert any("LQA reviewed 1 of 4" in w for w in warnings)
    assert any("never classified" in w for w in warnings)


def test_job_detail_carries_gate_checks(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from orbit8.server.app import _gate_checks
    from orbit8.controller import Job
    from orbit8.schemas import IntakeBrief
    j = Job.init(tmp_path / "jobs", "x", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["ko"]),
        source_files=[])
    assert _gate_checks(j) == {"gate_warnings": [], "gate_blockers": []} \
        or _gate_checks(j) == {}
