"""#103 / #125 PR 6: a person's request or correction becomes a client LQA
rule — a check that adds findings, or a suppression of findings a person
says are wrong — confirmed on sample matches, then run by every LQA."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from orbit8 import lqa_rules as lr
from orbit8 import lqa_rerun
from orbit8.actions import ActionContext, run as run_action
from orbit8.bug_report import CATEGORY_LABELS
from orbit8.controller import Job
from orbit8.gate_checks import GateConfig
from orbit8.graphs.lqa import LQAConfig, LQAContext, run_lqa_stage
from orbit8.memory import RunDB
from orbit8.schemas import BugType, Domain, UniqueString

from test_drop_apply import _job, advance

LONG_UI = "Open the inventory and settings menu"          # 36 characters


class FakeAI:
    """Answers with the rule it is given; records what it was asked."""
    name, model, tokens_spent = "fake", "f", 0.0

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked = []

    def complete(self, system, user, **kw):
        self.asked.append(user)
        return json.dumps(self.answers.pop(0))


UI_OVER_20 = {"kind": "check", "name": "UI strings over 20 characters",
              "conditions": [{"field": "type", "op": "eq", "value": "ui"},
                             {"field": "target_length", "op": "gt",
                              "value": 20}],
              "severity": "medium", "message": "UI text over 20 characters",
              "locales": []}


@pytest.fixture
def job(tmp_path):
    job = _job(tmp_path)
    assert advance(job, approve=("G0", "SA", "G1", "G2"))[0] == "G3"
    db = job._run_db("en")
    rows = db.all_segments()
    # one long UI string, one long dialogue line, the rest short
    db.label(rows[0]["uid"], Domain.UI)
    db.record(rows[0]["uid"], status="accepted", target=LONG_UI)
    db.label(rows[1]["uid"], Domain.DIALOGUE)
    db.record(rows[1]["uid"], status="accepted",
              target="A long line of dialogue, not UI at all")
    for row in rows[2:]:
        db.label(row["uid"], Domain.UI)
        db.record(row["uid"], status="accepted", target="Short")
    # and one LQA finds a problem in (the source leaked into it)
    db.record(rows[-1]["uid"], status="accepted", target="Short 退出")
    return job


# ------------------------------------------------------------- a check

def test_flag_ui_strings_over_20_characters(job):
    ai = FakeAI(UI_OVER_20)
    rule = lr.propose(job, "flag UI strings over 20 characters", by="lead",
                      provider=ai)
    assert "flag UI strings over 20 characters" in ai.asked[0]
    assert rule.kind == "check" and rule.review.state == "pending"
    # the samples the person confirms: only the long UI string
    assert [s["target"] for s in rule.samples["items"]] == [LONG_UI]
    assert rule.samples["counts"] == {"en": 1, "ja": 0}
    lr.confirm(job, rule.id, by="lead")

    lqa_rerun.rerun_lqa(job, "en", scope="all", by="lead")
    report = job._latest_lqa_report("en")
    custom = [vf.finding for item in report.items for vf in item.findings
              if vf.finding.bug_type is BugType.CUSTOM]
    assert len(custom) == 1 and custom[0].tier == 1
    assert "client rule: UI strings over 20 characters" in custom[0].message
    assert report.by_bug_type["custom"] == 1
    assert report.cascade_ledger["rules_flagged"] == 1
    assert CATEGORY_LABELS["custom"] == "Client rule"


def test_without_the_ai_the_plain_reading_is_marked(job):
    rule = lr.propose(job, "flag UI strings over 20 characters", by="lead")
    assert rule.written_by == "plain"
    assert {(c.field, c.op, c.value) for c in rule.conditions} == {
        ("target_length", "gt", 20), ("type", "eq", "ui")}
    assert rule.samples["counts"]["en"] == 1
    with pytest.raises(lr.RuleError, match="without the AI"):
        lr.propose(job, "make it nicer", by="lead")


def test_a_correction_excludes_marked_samples_and_revises(job):
    loose = {**UI_OVER_20, "conditions": [
        {"field": "target_length", "op": "gt", "value": 20}]}
    ai = FakeAI(loose, UI_OVER_20)
    rule = lr.propose(job, "flag long strings", by="lead", provider=ai)
    assert rule.samples["counts"]["en"] == 2
    dialogue = next(s for s in rule.samples["items"]
                    if s["type"] == "dialogue")
    rule = lr.correct(job, rule.id, by="lead", wrong=[dialogue["uid"]])
    assert rule.samples["counts"]["en"] == 1
    assert rule.conditions[-1].op == "not_in"
    rule = lr.correct(job, rule.id, by="lead", note="only UI strings",
                      provider=ai)
    assert "only UI strings" in ai.asked[-1]
    assert len(rule.review.corrections) == 2
    with pytest.raises(lr.RuleError, match="mark samples"):
        lr.correct(job, rule.id, by="lead")


# ---------------------------------------------------- a wrong finding

def test_a_finding_said_to_be_wrong_does_not_come_back(job):
    lqa_rerun.rerun_lqa(job, "en", scope="all", by="lead")
    item = job._latest_lqa_report("en").items[0]
    finding = item.findings[0].finding.model_dump(mode="json")
    rule = lr.propose_from_finding(job, "en", item.uid, finding,
                                   "the client wants it this way", by="pm")
    assert rule.kind == "suppress" and rule.locales == ["en"]
    assert rule.samples["counts"]["en"] >= 1
    lr.confirm(job, rule.id, by="lead")
    lqa_rerun.rerun_lqa(job, "en", scope="all", by="lead")
    again = job._latest_lqa_report("en")
    left = [vf.finding for it in again.items if it.uid == item.uid
            for vf in it.findings]
    assert not any(f.bug_type.value == finding["bug_type"]
                   and f.evidence == finding["evidence"] for f in left)
    assert again.cascade_ledger["rules_suppressed"] >= 1
    with pytest.raises(lr.RuleError, match="say why"):
        lr.propose_from_finding(job, "en", item.uid, finding, " ", by="pm")


def test_the_ai_writes_a_narrow_suppression(job):
    ai = FakeAI({"kind": "suppress", "name": "coins is fine",
                 "conditions": [{"field": "finding_type", "op": "eq",
                                 "value": "terminology"},
                                {"field": "target", "op": "contains",
                                 "value": "coins"}], "locales": ["en"]})
    row = job._run_db("en").all_segments()[0]
    rule = lr.propose_from_finding(
        job, "en", row["uid"], {"bug_type": "terminology",
                                "message": "金币 should be gold",
                                "evidence": "coins"},
        "coins is the client's word", by="pm", provider=ai)
    assert "coins is the client's word" in ai.asked[0]
    assert rule.conditions[0].field == "finding_type"
    bad = FakeAI(UI_OVER_20)
    with pytest.raises(lr.RuleError, match="not a suppress"):
        lr.propose_from_finding(job, "en", row["uid"], {"bug_type": "x"},
                                "why", by="pm", provider=bad)


# ------------------------------------------------ the cascade, directly

def _db(folder: Path) -> RunDB:
    folder.mkdir(parents=True, exist_ok=True)
    db = RunDB(folder / "en.db")
    rows = [("u0", "开始游戏", LONG_UI), ("u1", "退出", "Quit 退出")]  # T1
    db.seed([UniqueString(uid=u, text=t, keys=[u]) for u, t, _ in rows])
    for uid, _t, target in rows:
        db.label(uid, Domain.UI)
        db.record(uid, status="accepted", target=target,
                  resolution="translated")
    return db


def _run(db, rules):
    cfg = LQAConfig(game="G", source_lang="zh", locale="en",
                    deterministic_only=True,
                    gate=GateConfig(source_lang="zh", target_lang="en"))
    return run_lqa_stage(LQAContext(provider=None, cfg=cfg, run_db=db,
                                    rules=rules), "j")


def test_rules_in_the_cascade_keep_its_audit_whole(tmp_path):
    # a run re-queues what it flags, so each run gets its own database
    plain = _run(_db(tmp_path / "plain"), [])
    before = {it.uid: [vf.finding for vf in it.findings]
              for it in plain.items}
    assert "u1" in before                          # source leaked
    check = lr.RuleSpec(**UI_OVER_20)
    quiet = lr.RuleSpec(kind="suppress", name="spaces are fine",
                        conditions=[lr.Condition(field="source", op="eq",
                                                 value="退出")])
    report = _run(_db(tmp_path / "rules"), [check, quiet])  # audited
    by_uid = {it.uid: it for it in report.items}
    assert "u1" not in by_uid                    # its findings suppressed
    assert by_uid["u0"].findings[-1].finding.bug_type is BugType.CUSTOM
    led = report.cascade_ledger
    assert (led["rules"], led["rules_flagged"]) == (2, 1)
    assert led["rules_suppressed"] == len(before["u1"])


def test_what_a_rule_cannot_say():
    with pytest.raises(lr.RuleError, match="pattern"):
        lr.RuleSpec(kind="check", name="x", message="m", conditions=[
            lr.Condition(field="target", op="matches", value="(")]).check()
    with pytest.raises(lr.RuleError, match="looks at strings"):
        lr.RuleSpec(kind="check", name="x", message="m", conditions=[
            lr.Condition(field="finding_type", op="eq",
                         value="grammar")]).check()
    with pytest.raises(lr.RuleError, match="number"):
        lr.RuleSpec(kind="check", name="x", message="m", conditions=[
            lr.Condition(field="target_length", op="gt",
                         value="20")]).check()
    with pytest.raises(ValueError):
        lr.Condition(field="key_name", op="eq", value="x")


# --------------------------------------------------- client, API, chat

def test_a_client_rule_runs_on_every_job_of_the_client(job, tmp_path):
    rule = lr.propose(job, "flag UI strings over 20 characters", by="lead")
    lr.confirm(job, rule.id, by="lead", scope="client")
    other = Job(job.store.root, "other")
    other.store.save_control({**job.control, "job_id": "other"})
    assert [r.id for r in lr.active(other)] == [rule.id]
    view = lr.overview(job)
    assert view["rules"] == [] and view["client_rules"][0]["id"] == rule.id
    lr.switch(job, rule.id, on=False)
    assert lr.active(other) == [] and lr.active(job) == []
    pending = lr.propose(job, "flag UI strings over 20 characters",
                         by="lead")
    with pytest.raises(lr.RuleError, match="confirmed"):
        lr.switch(job, pending.id, on=True)
    lr.discard(job, pending.id, by="lead")
    with pytest.raises(lr.RuleError, match="already discarded"):
        lr.confirm(job, pending.id, by="lead")


def test_the_routes(job, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    from orbit8.server import lqa_rules_api
    monkeypatch.delenv("ORBIT8_BASIC_AUTH", raising=False)
    monkeypatch.delenv("ORBIT8_PE_LEADS", raising=False)
    root = job.store.root
    client = TestClient(create_app(jobs_root=root,
                                   runner=JobRunner(root, dry_run=True)))
    base = f"/jobs/{job.job_id}/lqa/rules"
    r = client.post(base, json={"request": "flag UI strings over 20 "
                                           "characters"})
    assert r.status_code == 200, r.text
    rid = r.json()["rule"]["id"]
    assert r.json()["pending"] == 1
    assert client.post(base, json={"request": "nicer"}).status_code == 409
    monkeypatch.setattr(lqa_rules_api, "is_lead", lambda u: False)
    assert client.put(f"{base}/{rid}/confirm", json={}).status_code == 403
    monkeypatch.setattr(lqa_rules_api, "is_lead", lambda u: True)
    ok = client.put(f"{base}/{rid}/confirm", json={"scope": "job"})
    assert ok.json()["rule"]["review"]["state"] == "confirmed"
    assert client.put(f"{base}/{rid}/switch",
                      json={"on": False}).json()["rule"]["active"] is False
    row = job._run_db("en").all_segments()[0]
    f = client.post(f"{base}/from-finding", json={
        "locale": "en", "uid": row["uid"], "reason": "fine",
        "finding": {"bug_type": "length", "evidence": "x"}})
    assert f.json()["rule"]["kind"] == "suppress"
    assert client.post(f"{base}/from-finding", json={
        "locale": "xx", "uid": "u", "reason": "r",
        "finding": {}}).status_code == 422


def test_the_chat_proposes_but_never_confirms(job):
    out = run_action("propose_lqa_rule", job,
                     {"request": "flag UI strings over 20 characters"},
                     ActionContext(by="pm"))
    assert out["status"] == "proposed" and out["matches"]["en"] == 1
    assert lr.active(job) == []
