"""Issue #22: TESTING failed on every run because the model wrote the kind
of check ("UI Overflow") in `domain`; 80 cases → 80 errors → a 16 KB
message flooding the job page. Replayed here with a scripted model."""
from __future__ import annotations

import json
import re

import pytest
from pydantic import ValidationError

from orbit8.agents import generate_test_cases
from orbit8.llm import complete_json, summarize_validation
from orbit8 import agents, schemas
from orbit8.schemas import Domain

# Through the module: pytest would try to collect classes named Test*.
CaseModel, PlanModel = schemas.TestCase, schemas.TestPlan


class Scripted:
    name, model = "scripted", "t"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.tokens_spent = 0.0

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        self.calls.append(user)
        return self.replies.pop(0)


def _plan(domain: str, n: int = 80, trailing_comma: bool = False) -> str:
    cases = [{"id": f"TC-{i:03d}", "domain": domain, "title": "check",
              "steps": ["open"], "expected": "fits", "keys": []} for i in range(n)]
    text = json.dumps({"game": "G", "target_lang": "zh", "tester_hours": 8,
                       "cases": cases, "coverage_note": "n/a"})
    return text.replace("]}", "],}") if trailing_comma else text


@pytest.mark.parametrize("raw, expected", [
    ("UI Overflow", Domain.UI), ("ui", Domain.UI), ("Dialogue flow", Domain.DIALOGUE),
    ("ITEM_DESC", Domain.ITEM_DESC), ("Quest log", Domain.MAP),
    ("Settings menu", Domain.UI), ("Tutorial popups", Domain.SYSTEM),
    ("Store page", Domain.MARKETING), ("界面溢出", Domain.UI),
])
def test_check_labels_map_to_their_domain(raw, expected):
    case = CaseModel(id="a", domain=raw, title="t", steps=[], expected="e")
    assert case.domain is expected


def test_a_truly_unknown_domain_still_fails():
    with pytest.raises(ValidationError):
        CaseModel(id="a", domain="banana", title="t", steps=[], expected="e")


class Asked(Scripted):
    """Answers each call with as many cases as it asks for, in the shape
    the #22 report had (check type in `domain`, a trailing comma)."""

    def __init__(self):
        super().__init__()
        self.budgets = []

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        self.calls.append(user)
        self.budgets.append(max_tokens)
        n = int(re.search(r"EXACTLY (\d+) test case", user).group(1))
        cases = [{"id": "TC-001", "domain": "UI Overflow", "title": "check",
                  "steps": ["open"], "expected": "fits", "keys": []}
                 for _ in range(n)]
        return json.dumps({"cases": cases, "coverage_note": "n/a"}
                          ).replace("]}", "],}")


def test_the_plan_is_written_in_small_calls_that_fit():
    """#139: 80 cases in one 6000-token answer ran out of room, and the
    repair dropped `steps` and `expected` to fit. Now no call asks for
    more than CASES_PER_CALL cases, with room for every one of them."""
    provider = Asked()
    plan, _ = generate_test_cases(
        provider, game="demogame2", target_lang="zh",
        domain_counts={"ui": 40, "dialogue": 40}, tester_hours=8,
        samples=[("K1", "Start", "开始", "ui"), ("K2", "Hi", "你好", "dialogue")])
    assert len(plan.cases) == 80
    assert [c.id for c in plan.cases] == [f"TC-{i:03d}" for i in range(1, 81)]
    asked = [int(re.search(r"EXACTLY (\d+)", u).group(1)) for u in provider.calls]
    assert sum(asked) == 80 and max(asked) <= agents.CASES_PER_CALL
    assert all(b >= 1000 + n * agents.TOKENS_PER_CASE
               for b, n in zip(provider.budgets, asked))
    # each call sees its own domain's strings only
    ui_call = next(u for u in provider.calls if "`ui` domain" in u)
    assert "开始" in ui_call and "你好" not in ui_call


def test_a_call_that_still_loses_its_steps_fails_loudly():
    no_steps = json.dumps({"cases": [{"id": "a", "domain": "ui", "title": "t",
                                      "expected": "e"}]})
    provider = Scripted(no_steps, no_steps)
    with pytest.raises(RuntimeError, match="TestCaseBatch"):
        generate_test_cases(provider, game="G", target_lang="zh",
                            domain_counts={"ui": 1}, tester_hours=1,
                            samples=[])


@pytest.mark.parametrize("volume, hours, expected", [
    ({"ui": 40, "dialogue": 40}, 8, {"ui": 40, "dialogue": 40}),
    ({"ui": 70, "dialogue": 10}, 4, {"ui": 35, "dialogue": 5}),
    ({"ui": 500, "map": 1}, 2, {"ui": 19, "map": 1}),   # every domain gets one
    ({"ui": 3, "system": 2}, 8, {"ui": 3, "system": 2}),  # never more than strings
    ({"ui": 0}, 8, {}),
])
def test_case_counts_follow_hours_and_volume(volume, hours, expected):
    assert agents.plan_case_counts(volume, hours) == expected


def test_nothing_translated_means_no_ai_call():
    provider = Scripted()
    plan, _ = generate_test_cases(provider, game="G", target_lang="zh",
                                  domain_counts={}, tester_hours=8, samples=[])
    assert plan.cases == [] and provider.calls == []


def test_errors_are_summarised_for_the_repair_and_the_job_page():
    provider = Scripted(_plan("banana"), _plan("banana"))
    with pytest.raises(RuntimeError) as err:
        complete_json(provider, "s", "u", PlanModel)
    message = str(err.value)
    assert len(message) < 1200, len(message)
    assert "80 validation error(s)" in message and "cases.*.domain" in message
    assert "×80" in message
    # the repair prompt carries the same one-line instruction, not 80 copies
    assert provider.calls[1].count("cases.*.domain") == 1


def test_summary_groups_by_field_pattern():
    try:
        PlanModel.model_validate_json(_plan("banana", n=3))
    except ValidationError as err:
        text = summarize_validation(err)
    assert text.splitlines()[0] == "3 validation error(s) in TestPlan:"
    assert len(text.splitlines()) == 2


def test_runner_caps_the_error_shown_on_the_job_page(tmp_path, monkeypatch):
    from orbit8.controller import Job
    from orbit8.schemas import IntakeBrief
    from orbit8.server.runner import MAX_ERROR_CHARS, JobRunner
    source = tmp_path / "s.json"
    source.write_text('{"K": "v"}', encoding="utf-8")
    Job.init(tmp_path / "jobs", "j1", intake=IntakeBrief(
        game="G", source_lang="en", target_locales=["zh"]),
        source_files=[str(source)])

    def boom(self, *a, **k):
        raise RuntimeError("x" * 20_000)
    monkeypatch.setattr(Job, "next_step", boom)
    runner = JobRunner(tmp_path / "jobs", dry_run=True)
    runner._run("j1")
    state = runner.state("j1")
    assert state.status == "error"
    assert len(state.error) < MAX_ERROR_CHARS + 100
    assert "more characters in the server log" in state.error
