"""Chat orchestrator: the JSON tool loop drives real controller tools; the
model layer is scripted so tests are deterministic and offline."""
import json
from pathlib import Path

import pytest

from orbit8.controller import Job
from orbit8.orchestrator import ChatOrchestrator
from orbit8.schemas import IntakeBrief


class ScriptedProvider:
    name = "scripted"
    model = "test"
    tokens_spent = 0.0

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.prompts = []

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        self.prompts.append(user)
        return self.outputs.pop(0)


@pytest.fixture()
def job(tmp_path: Path) -> Job:
    source = tmp_path / "s.json"
    source.write_text(json.dumps({"UI_A": "你好"}), encoding="utf-8")
    intake = IntakeBrief(game="G", source_lang="zh", target_locales=["ko"])
    return Job.init(tmp_path / "jobs", "j1", intake=intake,
                    source_files=[str(source)])


def _call(tool, args=None, message=None):
    return json.dumps({"tool": tool, "args": args or {}, "message": message})


def test_status_then_respond(job: Job):
    provider = ScriptedProvider([
        _call("status"),
        _call("respond", message="Job is at INTAKE, no gates approved."),
    ])
    chat = ChatOrchestrator(job, provider, operator="operator", dry_run=True)
    reply = chat.turn("现在到哪一步了？")
    assert "INTAKE" in reply
    # the status observation reached the model on the second step
    assert '"phase": "INTAKE"' in provider.prompts[1]


def test_empty_respond_is_retried_not_shown(job: Job):
    provider = ScriptedProvider([
        _call("status"),
        _call("respond", message=""),
        _call("respond", message="No files produced yet."),
    ])
    chat = ChatOrchestrator(job, provider, operator="operator", dry_run=True)
    reply = chat.turn("What files has it produced?")
    assert reply == "No files produced yet."
    assert "empty message" in provider.prompts[2]


def test_an_answer_in_args_is_used_not_retried(job: Job):
    """Live 2026-11-17: the answer arrived as args.message, was read as
    empty, and a second model call was spent asking for it again."""
    provider = ScriptedProvider([
        _call("respond", args={"message": "Nothing has run yet."}),
    ])
    chat = ChatOrchestrator(job, provider, operator="operator", dry_run=True)
    assert chat.turn("status?") == "Nothing has run yet."
    assert len(provider.prompts) == 1


def test_empty_respond_twice_gets_readable_fallback(job: Job):
    provider = ScriptedProvider([
        _call("status"),
        _call("respond", message=None),
        _call("respond", message="  "),
    ])
    chat = ChatOrchestrator(job, provider, operator="operator", dry_run=True)
    reply = chat.turn("What files has it produced?")
    assert "(empty reply)" not in reply
    assert "status" in reply


def test_next_step_and_gate_stop(job: Job):
    provider = ScriptedProvider([
        _call("next_step"),
        _call("respond", message="Ran intake analysis; now waiting on G0."),
    ])
    chat = ChatOrchestrator(job, provider, operator="operator", dry_run=True)
    chat.turn("推进一步")
    assert job.store.exists(0, "market_report")     # the tool really ran
    assert '"pending_gate": "G0"' in provider.prompts[1]


def test_approve_records_operator_not_model(job: Job):
    provider = ScriptedProvider([
        _call("next_step"),
        _call("approve", {"gate": "G0"}),
        _call("respond", message="G0 approved."),
    ])
    chat = ChatOrchestrator(job, provider, operator="operator", dry_run=True)
    chat.turn("跑市场分析，然后我确认通过 G0")
    record = job.control["approvals"]["G0"]
    assert record["by"] == "operator"                   # the human, never the LLM
    assert "chat" in record["note"]


def test_out_of_order_approve_is_an_error_observation(job: Job):
    provider = ScriptedProvider([
        _call("approve", {"gate": "G3"}),           # G3 is not pending
        _call("respond", message="Cannot approve G3 yet."),
    ])
    chat = ChatOrchestrator(job, provider, operator="operator", dry_run=True)
    chat.turn("approve G3")
    assert "G3" not in job.control["approvals"]     # controller refused
    assert "error" in provider.prompts[1].lower()   # error surfaced as data


def test_unknown_tool_is_reported_to_the_model(job: Job):
    provider = ScriptedProvider(
        [_call("delete_everything")] +              # not in the tool set
        [_call("respond", message="I cannot do that")])
    chat = ChatOrchestrator(job, provider, operator="operator", dry_run=True)
    chat.turn("do something weird")
    assert "unknown tool" in provider.prompts[1]


def test_the_step_limit_reply_says_what_was_done(job: Job):
    """The old message named neither what the turn learned nor what to
    type next, so the operator restarted work already done. An unfinished
    turn should be resumable."""
    reply = ChatOrchestrator._step_limit_reply([
        '[tool] list_files({"dir": "10-received"}) -> ["a.xlsx", "b.xlsx"]',
        '[tool] standardize({"files": ["a.xlsx"]}) -> error: bad format',
    ])
    assert "list_files" in reply and "standardize" in reply
    assert "error: bad format" in reply          # failures stay visible
    assert "continue" in reply                   # and how to resume


def test_a_long_result_is_summarised_not_dumped(job: Job):
    """The summary must stay readable — replaying 12KB of tool output
    would bury the one line that matters."""
    reply = ChatOrchestrator._step_limit_reply(
        ['[tool] inspect_file({"path": "big.po"}) -> ' + "x" * 5000])
    assert "5000 chars" in reply
    assert "xxxxxxxxxx" not in reply


def test_the_step_cap_is_env_overridable(monkeypatch):
    """Tunable per box for the same reason as the context budget: what
    counts as a long turn depends on the project."""
    from orbit8.orchestrator import MAX_STEPS_PER_TURN, max_steps_per_turn
    monkeypatch.delenv("ORBIT8_MAX_STEPS", raising=False)
    assert max_steps_per_turn() == MAX_STEPS_PER_TURN
    monkeypatch.setenv("ORBIT8_MAX_STEPS", "30")
    assert max_steps_per_turn() == 30
    monkeypatch.setenv("ORBIT8_MAX_STEPS", "nonsense")
    assert max_steps_per_turn() == MAX_STEPS_PER_TURN


def test_repeating_one_call_stops_before_the_step_cap(job: Job):
    """This used to run to the 14-step limit and report "step limit",
    which hid WHY. A tool called repeatedly with identical args returns
    identical results — no new information — so the turn now stops and
    says so, whether or not the call "succeeded"."""
    provider = ScriptedProvider([_call("status")] * 14)
    chat = ChatOrchestrator(job, provider, operator="operator", dry_run=True)
    reply = chat.turn("check the status forever")
    assert "returned the same result" in reply
    assert len(provider.prompts) < 14                # stopped early


def test_a_confirmation_request_ends_the_turn(job: Job):
    """Live 2026-11-18: the model called a gated action 14 times in one
    turn; each result held a new token, so nothing caught the repeat and
    the operator got neither a reply nor a button."""
    provider = ScriptedProvider([_call("reclassify", {"scope": "all"})] * 5)
    chat = ChatOrchestrator(job, provider, operator="operator", dry_run=True)
    real = chat._tools
    chat._tools = lambda: {**real(), "reclassify": lambda a: (
        "CONFIRMATION_REQUIRED: this action was NOT performed. Tell the "
        "user: Re-classify 66 strings with AI (all strings). A Confirm "
        "button is shown with your reply; they press it to run it. "
        "[token=abc]")}
    reply = chat.turn("run the reclassify again")
    assert len(provider.prompts) == 1
    assert reply.startswith("This needs your confirmation: Re-classify 66")
    assert "token" not in reply


def test_stop_ends_the_turn_at_the_next_step(job: Job):
    provider = ScriptedProvider([_call("status")] * 5)
    chat = ChatOrchestrator(job, provider, operator="operator", dry_run=True)
    chat.stop_requested = lambda: len(provider.prompts) >= 1
    reply = chat.turn("keep checking")
    assert reply == "Stopped, as you asked. Done before stopping: status."
    assert len(provider.prompts) == 1


# ------------------------------------------------- job_files (#17)

def _job_files(job: Job) -> dict:
    chat = ChatOrchestrator(job, ScriptedProvider([]), operator="operator",
                            dry_run=True)
    return json.loads(chat._t_job_files({}))


def test_job_files_says_when_nothing_is_produced_yet(job: Job):
    result = _job_files(job)
    assert result["produced"] == 0
    assert "Nothing to open or send yet" in result["note"]
    kinds = [g["kind"] for g in result["groups"]]
    assert "delivery" not in kinds and "translation" not in kinds


def test_job_files_groups_what_a_person_asks_about(job: Job):
    root = job.store.job_dir
    (root / "exports").mkdir()
    (root / "exports" / "game.delivery.ko.xlsx").write_bytes(b"x")
    (root / "exports" / "translated.ko.json").write_text("{}")
    (root / "exports" / "glossary_terms.json").write_text("[]")
    (root / "s5").mkdir(exist_ok=True)
    (root / "s5" / "bug_report.ko.xlsx").write_bytes(b"x")
    result = _job_files(job)
    by_kind = {g["kind"]: g for g in result["groups"]}
    assert [g["kind"] for g in result["groups"]][:4] == [
        "delivery", "translation", "lqa_report", "glossary"]
    assert by_kind["delivery"]["files"][0]["filename"] == "game.delivery.ko.xlsx"
    assert by_kind["delivery"]["files"][0]["locale"] == "ko"
    assert result["produced"] == 4 and "note" not in result
    assert by_kind["stage"]["by_step"]           # working files, by step


def test_job_files_caps_long_groups(job: Job):
    (job.store.job_dir / "exports").mkdir()
    for i in range(30):
        (job.store.job_dir / "exports" / f"part{i:02}.delivery.ko.xlsx").write_bytes(b"x")
    [delivery] = [g for g in _job_files(job)["groups"] if g["kind"] == "delivery"]
    assert delivery["count"] == 30 and len(delivery["files"]) == 25
    assert delivery["more"] == 5


def test_files_question_is_answered_from_one_job_files_call(job: Job):
    provider = ScriptedProvider([
        _call("job_files"),
        _call("respond", message="Nothing to send yet."),
    ])
    chat = ChatOrchestrator(job, provider, operator="operator", dry_run=True)
    assert chat.turn("What files has it produced?") == "Nothing to send yet."
    assert '"produced": 0' in provider.prompts[1]


def test_the_prompt_points_files_questions_at_job_files():
    from orbit8.orchestrator import SYSTEM
    assert '"job_files"' in SYSTEM and "do not walk folders" in SYSTEM
    assert "job_files" in ChatOrchestrator.tool_names()
