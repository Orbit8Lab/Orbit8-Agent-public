"""The client's answers to source queries reach the work (#173): the
translator and the post-editor's AI see, for each string, what the client
said about its source — an agreed correction, the name to use, the value
a rule has, whether the text ships."""
from __future__ import annotations

import json

import pytest

from orbit8 import agents
from orbit8 import source_issues as si
from orbit8.pe import ai as pe_ai

from test_drop_apply import _job, advance


@pytest.fixture
def job(tmp_path):
    job = _job(tmp_path)
    advance(job, approve=("G0", "SA", "G1"))
    return job


def _uid(job, text="退出"):
    return next(u.uid for u in job._uniques() if u.text == text)


def _answered(job):
    rule = si.raise_query(job, category="rule_conflict", by="pm",
                          uids=[_uid(job, "开始游戏")],
                          title="Storm starts", question="Minute 5 or 4.5?")
    si.update(job, rule["id"], by="pm", answer="Minute 5.")
    typo = si.raise_query(job, category="typo", by="pm",
                          uids=[_uid(job, "你好，旅行者")],
                          question="Typo?", suggested_fix="你好，旅人")
    scope = si.raise_query(job, category="scope", by="pm",
                           uids=[_uid(job, "按住空格跳跃")],
                           title="Test text", question="Shipped?")
    data = json.loads((job.store.job_dir / si.FILENAME).read_text("utf-8"))
    for q in data["queries"]:
        if q["id"] == typo["id"]:
            q["instances"][0]["choice"] = "agree"
        if q["id"] == scope["id"]:
            q["instances"][0]["choice"] = "remove"
            q["instances"][0]["reply"] = "dev only"
    (job.store.job_dir / si.FILENAME).write_text(
        json.dumps(data, ensure_ascii=False), "utf-8")
    # open and unanswered: says nothing yet
    si.raise_issue(job, _uid(job), category="ambiguous", note="?", by="pe")
    # suggested: nobody confirmed it
    si.suggest(job, [{"group": "g", "category": "typo", "origin": "rule:x",
                      "question": "?", "instances": [
                          {"uid": _uid(job, "收集金币可以升级")}]}])


def test_each_string_gets_what_the_client_said(job):
    _answered(job)
    notes = si.client_notes(job)
    assert set(notes) == {_uid(job, "开始游戏"), _uid(job, "你好，旅行者"),
                          _uid(job, "按住空格跳跃")}
    (rule,) = notes[_uid(job, "开始游戏")]
    assert "Minute 5 or 4.5?" in rule and "Minute 5." in rule
    (typo,) = notes[_uid(job, "你好，旅行者")]
    assert "你好，旅人" in typo and "agreed" in typo
    scope = " ".join(notes[_uid(job, "按住空格跳跃")])
    assert "not shipped" in scope and "Client note: dev only" in scope


def test_a_withdrawn_query_says_nothing(job):
    q = si.raise_query(job, category="ambiguous", by="pm",
                       uids=[_uid(job)], question="?")
    si.update(job, q["id"], by="pm", answer="the menu")
    assert si.client_notes(job)
    si.update(job, q["id"], by="pm", status="withdrawn")
    assert si.client_notes(job) == {}


class Capture:
    name, model, tokens_spent = "cap", "cap", 0.0

    def __init__(self):
        self.users = []

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        self.users.append(user)
        return json.dumps({"items": [
            {"key": "k1", "target_text": "x", "term_decisions": {},
             "notes": None}]})


def test_the_translator_reads_the_answers():
    provider = Capture()
    agents.translate_batch(
        provider, [("k1", "你好，旅行者")], source_lang="zh", target_lang="en",
        game="G", domain=None, glossary_brief=None, style_brief=None,
        source_notes={"k1": ["The client agreed to correct the source to "
                             "“你好，旅人” — translate that."]})
    assert "CLIENT ANSWERS ABOUT THE SOURCE" in provider.users[0]
    assert "- k1: The client agreed" in provider.users[0]


def test_the_post_editors_ai_reads_them_too():
    prompt = pe_ai.build_prompt(
        {"uid": "u1", "source": "开始游戏", "mt_target": "", "target": ""},
        source_lang="zh", locale="en", pivot_lang=None, glossary=None,
        style=None, neighbours=[], tm=[], qa=[],
        source_notes=["Client answer on “Storm starts”: Minute 5."])
    assert "CLIENT ANSWERS ABOUT THE SOURCE" in prompt
    assert "Minute 5." in prompt


def test_translation_carries_the_answers(job, monkeypatch):
    """The production run hands the job's answers to the translate stage."""
    _answered(job)
    from orbit8 import controller
    seen = []
    real = controller.run_translate_stage

    def spy(ctx, *args, **kwargs):
        seen.append(ctx.source_notes)
        return real(ctx, *args, **kwargs)
    monkeypatch.setattr(controller, "run_translate_stage", spy)
    job.approve("G2", by="pm")
    for _ in range(10):
        if seen:
            break
        job.next_step(None, dry_run=True)
    assert seen and seen[0] == si.client_notes(job)
