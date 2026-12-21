"""#94: every job action is one definition behind the web and the chat,
the chat sees the job's facts and the right skill, and operator
requests lead to the right action."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from orbit8 import actions
from orbit8.actions import ACTIONS, ActionContext, ActionError
from orbit8.chat_eval import judge, load_cases, run_eval
from orbit8.controller import Job
from orbit8.orchestrator import SYSTEM, ChatOrchestrator, action_words
from orbit8.schemas import DomainLabels, IntakeBrief
from orbit8.skill_docs import SkillLibrary, default_skills_dir

from test_classifier_lqa_scope import Classifier
from test_gaps import _fallback_labels
from test_pe_write_back import SOURCE, _walk

#: Mutating job routes that are deliberately NOT chat actions, and why.
#: A new route must be added to ACTIONS or here — that is the point.
WEB_ONLY = {
    "POST /jobs/{job_id}/approve": "chat tool `approve` (consent-gated)",
    "POST /jobs/{job_id}/run": "chat tool `next_step`",
    "DELETE /jobs/{job_id}": "deleting a job is web-only",
    "POST /jobs/{job_id}/glossary/locked-changes":
        "a lead keeps or accepts a locked term against the compare on the "
        "glossary history page; it decides what G1 freezes",
    "POST /jobs/{job_id}/glossary/restore":
        "terms are chosen in a version compare on the glossary history "
        "page; it only opens a session a person approves",
    "POST /jobs/{job_id}/organization": "moving a project to another "
                                        "organization is an operator's "
                                        "decision, web-only",
    "POST /jobs/{job_id}/lqa/rules/from-finding":
        "disputing a finding starts from the finding in the post-editor",
    "PUT /jobs/{job_id}/lqa/rules/{rid}/correct":
        "a rule is corrected against its sample table on the rules page",
    "PUT /jobs/{job_id}/lqa/rules/{rid}/confirm":
        "a lead confirms a rule after reading its samples (rules page)",
    "PUT /jobs/{job_id}/lqa/rules/{rid}/discard": "rules page",
    "PUT /jobs/{job_id}/lqa/rules/{rid}/switch": "rules page, lead-only",
    "PUT /jobs/{job_id}/source-issues/{iid}":
        "a client's answer is recorded on the Source issues tab",
    "POST /jobs/{job_id}/source-issues/{iid}/merge":
        "merging queries is done on the Source issues tab",
    "POST /jobs/{job_id}/source-issues/import": "file upload",
    "PUT /jobs/{job_id}/source": "file upload",
    "POST /jobs/{job_id}/glossary/review": "file upload",
    "POST /jobs/{job_id}/glossary/tables": "chat tools glossary_* cover it",
    "POST /jobs/{job_id}/chat": "the chat itself",
    "POST /jobs/{job_id}/chat/stop": "stops the chat's own turn",
    "POST /jobs/{job_id}/pe/sessions": "PE sessions are opened in the PE page",
    "PUT /jobs/{job_id}/sources/mapping": "column mapping is a form",
    "POST /jobs/{job_id}/sources": "file upload",
    "POST /jobs/{job_id}/drops": "file upload",
    "PUT /jobs/{job_id}/drops/{n}/correct": "re-pairing strings is a form",
    "DELETE /jobs/{job_id}/drops/{n}": "discarding an upload is web-only",
    "DELETE /jobs/{job_id}/sources": "file management",
    "PUT /jobs/{job_id}/source-analysis/style-brief": "a form (follow-up)",
    "PUT /jobs/{job_id}/source-analysis/settings": "lead settings form",
    "POST /jobs/{job_id}/references": "file upload",
    "PUT /jobs/{job_id}/references/mapping": "column mapping is a form",
    "DELETE /jobs/{job_id}/references": "file management",
    "POST /jobs/{job_id}/references/save": "file management",
    "POST /jobs/{job_id}/references/library": "file management",
    # the same actions as the TM routes (read_reference_file,
    # confirm_reference_script), for a glossary file
    "POST /jobs/{job_id}/references/glossary/script": "alias of a TM route",
    "PUT /jobs/{job_id}/references/glossary/script/confirm":
        "alias of a TM route",
}


@pytest.fixture()
def job(tmp_path: Path) -> Job:
    src = tmp_path / "s.json"
    src.write_text(json.dumps(SOURCE, ensure_ascii=False), encoding="utf-8")
    j = Job.init(tmp_path / "jobs", "act-ko", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["ko"]),
        source_files=[str(src)], pilot_size=2)
    _walk(j, "G3")
    return j


# --------------------------------------------------------------- parity

def test_every_job_route_is_an_action_or_deliberately_web_only(tmp_path):
    pytest.importorskip("fastapi")
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    app = create_app(jobs_root=tmp_path, runner=JobRunner(tmp_path,
                                                          dry_run=True))
    routes = {f"{m} {r.path}" for r in app.routes
              for m in (getattr(r, "methods", None) or ())
              if m in ("POST", "PUT", "DELETE")
              and r.path.startswith("/jobs/{job_id}")}
    declared = {a.http for a in ACTIONS.values()} | {
        "POST /jobs/{job_id}/gaps/fix"}
    assert declared <= routes, f"actions name missing routes: {declared - routes}"
    unaccounted = routes - declared - set(WEB_ONLY)
    assert not unaccounted, (
        f"new job routes need a chat action or a WEB_ONLY reason: "
        f"{sorted(unaccounted)}")


def test_every_action_is_a_chat_tool_and_in_the_prompt():
    assert set(ACTIONS) <= ChatOrchestrator.tool_names()
    for name in ACTIONS:
        assert f'"tool": "{name}"' in SYSTEM
    assert "To re-classify THIS job's strings use `reclassify`" in SYSTEM
    assert "Never ask for files this job already holds" in SYSTEM


# -------------------------------------------------------------- actions

def test_describe_states_scope_and_cost(job):
    _fallback_labels(job, n=2)
    text = actions.describe("reclassify", job, {"scope": "unclassified"})
    assert text.startswith("Re-classify 2 strings with AI")
    assert "About 1 AI calls" in text
    assert "4" in actions.describe("reclassify", job, {"scope": "all"})
    assert "Run LQA again on 4 ko strings" in actions.describe(
        "rerun_lqa", job, {"scope": "all"})
    with pytest.raises(ActionError) as err:
        actions.describe("rerun_lqa", job, {"locale": "ja"})
    assert err.value.status == 422


def test_run_synchronously_without_a_runner(job):
    stuck = _fallback_labels(job, n=2)
    ctx = ActionContext(by="eva", factory=lambda _l: Classifier("system"))
    result = actions.run("reclassify", job, {"scope": "unclassified"}, ctx)
    assert result["status"] == "done" and result["count"] == 2
    labels = {i.key: i for i in
              job.store.read(2, "domain_labels", DomainLabels).items}
    assert {labels[u].source for u in stuck} == {"llm"}
    with pytest.raises(ActionError) as err:
        actions.run("rerun_lqa", job, {}, ActionContext(is_lead=False))
    assert err.value.status == 403
    with pytest.raises(ActionError):
        actions.run("undo_approval", job, {"gate": "G2"}, ctx)  # no reason


# ------------------------------------------------- chat, end to end

class ChatScript:
    """The chat model: replays tool calls in order."""
    name, model, tokens_spent = "script", "s", 0.0

    def __init__(self, calls):
        self.calls, self.seen = list(calls), []

    def complete(self, system, user, **kw):
        self.seen.append((system, user))
        return json.dumps(self.calls.pop(0), ensure_ascii=False)


@pytest.fixture
def api(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.delenv("ORBIT8_PE_LEADS", raising=False)
    runner = JobRunner(tmp_path / "jobs",
                       provider_factory=lambda loc: Classifier("dialogue"))
    client = TestClient(create_app(jobs_root=tmp_path / "jobs",
                                   runner=runner))
    src = tmp_path / "s.json"
    src.write_text(json.dumps(SOURCE, ensure_ascii=False), encoding="utf-8")
    j = Job.init(tmp_path / "jobs", "chat-act", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["ko"]),
        source_files=[str(src)], pilot_size=2)
    _walk(j, "G3")
    return client, runner, j


def test_reclassify_from_chat_asks_with_cost_then_runs(api, monkeypatch):
    """The live request (2026-11-15) that got 'which files?' instead."""
    import orbit8.server.chat as chat_mod
    client, runner, job = api
    stuck = _fallback_labels(job, n=3)
    script = ChatScript([
        {"tool": "reclassify", "args": {"scope": "unclassified"}},
        {"tool": "reclassify", "args": {"scope": "unclassified"}},
        {"tool": "respond", "args": {}, "message": "Started."}])
    monkeypatch.setattr(chat_mod, "build_provider", lambda *a, **k: script)
    first = client.post(f"/jobs/{job.job_id}/chat",
                        json={"message": "can you re-classify all source "
                                         "text using AI"}).json()
    pending = first["pending"]
    assert pending["tool"] == "reclassify"
    assert pending["description"].startswith("Re-classify 3 strings with AI")
    # the model saw the job facts, the operation playbook and the vocabulary
    system, transcript = script.seen[0]
    assert "Operation skill: reclassify" in transcript
    assert "[skills — open one with read_skill]" in transcript
    assert "[job facts] string types" in transcript
    assert "WORDS OPERATORS USE" in system
    second = client.post(f"/jobs/{job.job_id}/chat",
                         json={"message": "yes",
                               "confirm_token": pending["token"]}).json()
    assert [a["tool"] for a in second["actions"]] == ["reclassify"]  # once
    runner.join(job.job_id, 10)
    labels = {i.key: i for i in
              job.store.read(2, "domain_labels", DomainLabels).items}
    assert {labels[u].domain.value for u in stuck} == {"dialogue"}


def test_a_call_that_cannot_run_is_answered_not_confirmed(api, monkeypatch):
    import orbit8.server.chat as chat_mod
    client, _runner, job = api
    script = ChatScript([
        {"tool": "rerun_lqa", "args": {"locale": "ja"}},
        {"tool": "respond", "args": {}, "message": "ja is not a target."}])
    monkeypatch.setattr(chat_mod, "build_provider", lambda *a, **k: script)
    body = client.post(f"/jobs/{job.job_id}/chat",
                       json={"message": "run lqa again for japanese"}).json()
    assert body["pending"] is None
    assert "not a target language" in script.seen[1][1]


# ------------------------------------------------------------ the eval

def test_the_eval_set_is_consistent():
    cases = load_cases()
    assert len(cases) >= 60
    assert {c["lang"] for c in cases} == {"en", "zh"}
    tools = ChatOrchestrator.tool_names()
    lib = SkillLibrary.load(default_skills_dir(), known_tools=set(tools))
    for case in cases:
        if case["expect_tool"]:
            assert case["expect_tool"] in tools, case["say"]
        if case["skill"]:
            got = [s.name for s in lib.for_request(
                case["say"], action_words=action_words())]
            assert case["skill"] in got, (case["say"], got)


def test_judge():
    case = {"expect_tool": "reclassify", "expect_args": {"scope": "all"}}
    assert judge(case, [{"tool": "status", "args": {}},
                        {"tool": "reclassify", "args": {"scope": "all"}}])["passed"]
    asked_files = judge(case, [{"tool": "analyze", "args": {"classify": True}}])
    assert not asked_files["passed"] and "analyze" in asked_files["why"]
    assert not judge({"expect_tool": None},
                     [{"tool": "rerun_lqa", "args": {}}])["passed"]


def test_run_eval_scores_a_model(job):
    """The harness end to end with a scripted model: one right, one that
    behaves like the live failure."""
    cases = [c for c in load_cases() if c["say"] in (
        "can you re-classify all source text using AI",
        "run LQA again on the post-edited text")]

    class Model:
        name, model, tokens_spent = "m", "m", 0.0

        def __init__(self):
            self.turn = []

        def complete(self, system, user, **kw):
            last = user.rsplit("[operator]", 1)[-1]
            if "CONFIRMATION_REQUIRED" in user.rsplit("[operator]", 1)[-1] \
                    or "Which files" in last:
                return json.dumps({"tool": "respond", "args": {},
                                   "message": "Please confirm."})
            if "re-classify" in last and "CONFIRMATION" not in last:
                return json.dumps({"tool": "reclassify",
                                   "args": {"scope": "all"}})
            return json.dumps({"tool": "respond", "args": {},
                               "message": "Which files should I use?"})

    report = run_eval(job, Model(), cases)
    assert report["total"] == 2 and report["passed"] == 1
    assert "run LQA again" in report["failures"][0]["say"]


# --------------------------------- one vocabulary; skills by meaning too

def _lib():
    return SkillLibrary.load(default_skills_dir(),
                             known_tools=set(ChatOrchestrator.tool_names()))


def test_action_words_live_once_in_the_registry():
    """The chat's glossary is generated from each action's synonyms, and
    every synonym also selects the skill about that action."""
    lib = _lib()
    by_action = {s.action: s.name for s in lib.skills if s.action}
    for action in ACTIONS.values():
        line = next(text for text in SYSTEM.splitlines()
                    if text.endswith(f"→ `{action.name}`"))
        for word in action.synonyms:
            assert repr(word) in line, (action.name, word)
            if action.name in by_action:
                got = [s.name for s in lib.for_request(
                    f"please {word} now", action_words=action_words())]
                assert by_action[action.name] in got, (word, got)


def test_skills_can_be_opened_by_name_from_the_index(job):
    agent = ChatOrchestrator(job, Classifier(), operator="t", skills=_lib())
    tools = agent._tools()
    index = tools["list_skills"]({})
    assert "- reclassify (any stage):" in index
    assert "- lqa (stage LQA):" in index
    opened = tools["read_skill"]({"name": "reclassify"})
    assert opened.startswith("# Operation skill: reclassify")
    assert "available:" in tools["read_skill"]({"name": "nope"})
    # wording no trigger knows loads no extra skill, but the index is
    # there so the model can open one by meaning
    context = agent.build_context("the categories look off to me").text
    assert "Operation skill" not in context
    assert "[skills — open one with read_skill]" in context


def test_confirm_runs_the_action_even_if_the_model_only_replies(api, monkeypatch):
    """The live turn (2026-11-17): after Confirm the model answered "it can
    only be confirmed from the console" and called nothing, so nothing ran.
    The press itself now runs the action; the model only reports it."""
    import orbit8.server.chat as chat_mod
    client, runner, job = api
    stuck = _fallback_labels(job, n=3)
    script = ChatScript([
        {"tool": "reclassify", "args": {"scope": "all"}},
        {"tool": "respond", "args": {}, "message": "Started."}])
    monkeypatch.setattr(chat_mod, "build_provider", lambda *a, **k: script)
    pending = client.post(f"/jobs/{job.job_id}/chat",
                          json={"message": "reclassify"}).json()["pending"]
    assert "This needs your confirmation" in client.get(
        f"/jobs/{job.job_id}/chat/history").json()["messages"][-1]["content"]
    body = client.post(f"/jobs/{job.job_id}/chat",
                       json={"message": "Yes, do it.",
                             "confirm_token": pending["token"]}).json()
    assert [a["tool"] for a in body["actions"]] == ["reclassify"]
    assert body["pending"] is None
    assert "has already run `reclassify`" in script.seen[1][1]
    runner.join(job.job_id, 10)
    labels = {i.key: i for i in
              job.store.read(2, "domain_labels", DomainLabels).items}
    assert {labels[u].domain.value for u in stuck} == {"dialogue"}


def test_a_stale_confirm_runs_nothing_and_asks_again(api, monkeypatch):
    import orbit8.server.chat as chat_mod
    client, _runner, job = api
    script = ChatScript([{"tool": "reclassify", "args": {"scope": "all"}}])
    monkeypatch.setattr(chat_mod, "build_provider", lambda *a, **k: script)
    body = client.post(f"/jobs/{job.job_id}/chat",
                       json={"message": "Yes, do it.",
                             "confirm_token": "issued-before-a-restart"}).json()
    assert "nothing ran" in script.seen[0][1]
    assert body["actions"] == []
    assert body["pending"]["tool"] == "reclassify"    # a fresh button


def test_the_next_turn_knows_the_confirmed_action_ran(api, monkeypatch):
    """Live 2026-11-18: reclassify ran on Confirm, and four minutes later
    the model said it was "still only queued" and sent the operator to
    "the console". It now sees what ran and that a button lasts one
    message, in the live session and after a replay."""
    import orbit8.server.chat as chat_mod
    from orbit8.server import chat_history
    client, runner, job = api
    _fallback_labels(job, n=3)
    script = ChatScript([
        {"tool": "reclassify", "args": {"scope": "all"}},
        {"tool": "respond", "args": {}, "message": "Started."},
        {"tool": "respond", "args": {}, "message": "It has run."}])
    monkeypatch.setattr(chat_mod, "build_provider", lambda *a, **k: script)
    url = f"/jobs/{job.job_id}/chat"
    token = client.post(url, json={"message": "reclassify"}).json()["pending"]["token"]
    client.post(url, json={"message": "Yes, do it.", "confirm_token": token})
    runner.join(job.job_id, 10)
    client.post(url, json={"message": "did it run?"})
    system, transcript = script.seen[2]
    assert "[pressed Confirm] Yes, do it." in transcript
    assert "[ran: reclassify" in transcript
    assert "a Confirm button was shown for: Re-classify" in transcript
    assert 'Nothing is ever "queued"' in system
    replayed = dict(enumerate(chat_history.replay(job.store.job_dir)))
    texts = [t for _role, t in replayed.values()]
    assert any(t.startswith("[pressed Confirm]") for t in texts)
    assert any("[ran: reclassify" in t for t in texts)
    # the trace records the run, so later sessions recall it as done
    from orbit8.episodic import EpisodicMemory
    episodes = EpisodicMemory(job.store.job_dir / "chat-traces").recent(10)
    reclass = [e for e in episodes if e.tool == "reclassify"]
    assert any(e.failed is None for e in reclass)               # it ran
    assert any(e.failed == "not run: it waited for Confirm" for e in reclass)
