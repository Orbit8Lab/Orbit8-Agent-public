"""#125 PR 3: a new version's difference is revised, checked against the
whole file, post-edited where a person had, and reviewed on its own."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from orbit8 import agents
from orbit8 import drop_apply as da
from orbit8 import lqa_rerun
from orbit8.gate_checks import GateConfig
from orbit8.graphs.lqa import LQAConfig, LQAContext, run_lqa_stage
from orbit8.memory import RunDB
from orbit8.pe import source as pe_source
from orbit8.schemas import BugType, Domain, MTPEQueue, UniqueString

from test_drop_apply import ALL, DAY30, _job, advance, by_text, send


def _post_edit(job, locale: str, text: str, target: str) -> None:
    row = by_text(job, locale)[text]
    result = job.apply_post_edits(locale, [{
        "uid": row["uid"], "status": "confirmed", "target": target,
        "snapshot": row["target"]}], by="editor", session_id="s1")
    assert result["applied"] == 1


@pytest.fixture
def day0(tmp_path):
    job = _job(tmp_path)
    assert advance(job, approve=ALL)[0] == "done"
    return job


# ------------------------------------------- revised from the old one

def test_a_changed_string_is_revised_from_its_old_translation(
        day0, monkeypatch):
    job = day0
    old = by_text(job)["退出"]["target"]
    seen = []
    real = agents.translate_batch

    def spy(provider, items, **kw):
        if kw.get("target_lang") == "en":
            seen.append((dict(items), kw.get("revisions") or {}))
        return real(provider, items, **kw)
    monkeypatch.setattr(agents, "translate_batch", spy)
    send(job, {"strings.json": DAY30})
    advance(job, approve=ALL)
    revised = {uid: rev for items, revs in seen for uid, rev in revs.items()}
    edited = by_text(job)["退出游戏"]["uid"]
    assert revised[edited] == ("退出", old)
    # new strings have nothing to start from
    assert by_text(job)["设置"]["uid"] not in revised
    # nothing kept from the first version was sent again
    sent = {text for items, _ in seen for text in items.values()}
    assert sent <= {"退出游戏", "设置", "按E键与人物交谈"}


def test_the_prompt_shows_the_old_source_and_translation():
    class Capture:
        name, model, tokens_spent = "capture", "c", 0.0
        prompt = ""

        def complete(self, system, user, **kw):
            Capture.prompt = user
            return json.dumps({"items": [{
                "key": "u0005", "target_text": "Quit Game",
                "term_decisions": {}, "notes": None}]})
    agents.translate_batch(Capture(), [("u0005", "退出游戏")],
                           source_lang="zh", target_lang="en", game="G",
                           revisions={"u0005": ("退出", "Quit")})
    assert "REVISED STRINGS" in Capture.prompt
    assert '- u0005: the source was "退出", translated "Quit"' in Capture.prompt
    # the item list the model answers is unchanged
    assert Capture.prompt.rstrip().endswith("u0005")


# ---------------------------------- post-edited ones go back to a person

def test_a_post_edited_string_whose_source_changed_goes_back(day0):
    job = day0
    _post_edit(job, "en", "退出", "Quit to menu")
    send(job, {"strings.json": DAY30})
    assert advance(job, approve=("G1", "G2"))[0] == "G3"
    en, ja = by_text(job, "en")["退出游戏"], by_text(job, "ja")["退出游戏"]
    assert (en["status"], en["resolution"]) == ("mtpe", "source_changed")
    # ja was never post-edited: it goes the usual way
    assert ja["resolution"] != "source_changed"
    queue = [i.uid for i in job.store.read(4, "mtpe_queue.en", MTPEQueue).items]
    assert en["uid"] in queue
    # post-editing this version: only its strings
    rows = pe_source.job_segments(job.store.job_dir, "en", "version",
                                  uids=da.work_uids(job))
    assert {r["source"] for r in rows} == {"退出游戏", "设置", "按E键与人物交谈"}
    assert next(r for r in rows if r["source"] == "退出游戏")[
        "mtpe_reason"] == "source_changed"


def test_g3_counts_only_this_versions_post_editing(day0):
    job = day0
    _post_edit(job, "en", "开始游戏", "Start!")            # kept, done before
    send(job, {"strings.json": DAY30})
    advance(job, approve=("G1", "G2"))
    assert job._post_edit_progress(["en"]) is None
    _post_edit(job, "en", "设置", "Settings")
    assert job._post_edit_progress(["en"]).startswith("en: 1 of ")


# ------------------------------------------- the whole-file check

def _db(tmp_path: Path) -> RunDB:
    db = RunDB(tmp_path / "en.db")
    rows = [("u0000", "开始游戏", "Start Game"), ("u0001", "退出", "Quit"),
            ("u0002", "开始游戏 ", "Begin"),            # new: same text
            ("u0003", "设置", "Settings")]              # new: fine
    db.seed([UniqueString(uid=u, text=t, keys=[u]) for u, t, _ in rows])
    for uid, _text, target in rows:
        db.label(uid, Domain.UI)
        db.record(uid, status="accepted", target=target, resolution="translated")
    return db


def _lqa(db: RunDB, uids):
    cfg = LQAConfig(game="G", source_lang="zh", locale="en",
                    deterministic_only=True, uids=uids,
                    gate=GateConfig(source_lang="zh", target_lang="en"))
    return run_lqa_stage(LQAContext(provider=None, cfg=cfg, run_db=db), "j")


def _consistency(report):
    return {item.uid: [f.finding.message for f in item.findings
                       if f.finding.bug_type is BugType.CONSISTENCY]
            for item in report.items}


def test_new_strings_are_checked_against_the_whole_file(tmp_path):
    report = _lqa(_db(tmp_path), frozenset({"u0002", "u0003"}))
    found = _consistency(report)
    assert "u0002" in found and "'Start Game'" in found["u0002"][0]
    # an old string is never reported by a run that does not cover it
    assert "u0000" not in found and not found.get("u0003")
    assert report.checked == 2


def test_a_run_over_everything_still_compares_everything(tmp_path):
    found = _consistency(_lqa(_db(tmp_path), None))
    assert {"u0000", "u0002"} <= set(found)


# -------------------------------------------------- scopes and reports

def test_the_version_scope(day0):
    job = day0
    with pytest.raises(ValueError, match="first version"):
        lqa_rerun.scope_uids(job._run_db("en"), "version", job)
    send(job, {"strings.json": DAY30})
    job.next_step(None, dry_run=True)
    uids = lqa_rerun.scope_uids(job._run_db("en"), "version", job)
    assert uids == da.work_uids(job) and len(uids) == 3


def test_run_reports_say_where_the_version_is(day0):
    from orbit8.server import run_reports
    job = day0
    send(job, {"strings.json": DAY30})
    advance(job, approve=("G1", "G2"))
    text = run_reports.message(job, {"kind": "pipeline", "status": "idle",
                                     "gate": "G3", "action": "review",
                                     "steps": 4})
    assert "Source version 2 (2 new, 1 changed, 1 removed)." in text
    assert "en: 3 of 3 translated" in text and "; ja: 3 of 3" in text
    assert "LQA " in text           # dry-run stand-ins draw findings


def test_the_job_page_knows_the_version(day0, tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.setenv("ORBIT8_BASIC_AUTH", "lead:pw1")
    job = day0
    client = TestClient(create_app(jobs_root=tmp_path / "jobs",
                                   runner=JobRunner(tmp_path / "jobs",
                                                    dry_run=True)))
    first = client.get(f"/jobs/{job.job_id}", auth=("lead", "pw1")).json()
    assert first["source_version"] is None
    send(job, {"strings.json": DAY30})
    job.next_step(None, dry_run=True)
    body = client.get(f"/jobs/{job.job_id}", auth=("lead", "pw1")).json()
    assert (body["source_version"], body["version_strings"]) == (2, 3)


def test_the_lqa_stage_counts_this_versions_strings(day0):
    from orbit8.gaps import stage_facts
    job = day0
    assert stage_facts(job)["LQA"]["locales"]["en"]["version_total"] is None
    send(job, {"strings.json": DAY30})
    advance(job, approve=("G1", "G2"))
    en = stage_facts(job)["LQA"]["locales"]["en"]
    assert (en["checked"], en["version_total"], en["version"]) == (3, 3, 2)
    assert en["segments_total"] == 6
