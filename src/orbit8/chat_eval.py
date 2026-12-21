"""Chat evaluation (#94): do operator requests lead to the right action?

`tests/chat_eval/cases.json` holds operator requests in English and
Chinese, each with the job action it should lead to (or none: answer or
ask). `run_eval` drives the real `ChatOrchestrator` on a job with a real
model. Read-only tools run for real; everything else is intercepted and
never executed, and job actions answer as the consent gate would, so the
model ends its turn as it would in production. A case passes when the
expected tool was called with the expected arguments, or, for "no action"
cases, when no job action or consequential tool was called.

Run on demand (it spends model calls), e.g.:

    orbit8 chat-eval --root jobs --job <job_id> --provider deepseek
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from .actions import ACTIONS

CASES = Path(__file__).resolve().parent.parent.parent / "tests" / "chat_eval" / "cases.json"

#: Tools that only read; they run for real so the model sees true data.
READ_ONLY = frozenset({"status", "list_artifacts", "read_artifact",
                       "list_files", "inspect_file", "explain",
                       "read_skill", "list_skills"})
#: Calls that change something; a "no action" case must not make them.
CONSEQUENTIAL = frozenset(ACTIONS) | {"approve", "next_step", "translate_po",
                                      "lqa_run", "deliver_po", "standardize",
                                      "update_glossary", "add_glossary_terms"}


def load_cases(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    return json.loads(Path(path or CASES).read_text(encoding="utf-8"))["cases"]


def _args_match(expected: Dict[str, Any], got: Dict[str, Any]) -> bool:
    return all(got.get(k) == v for k, v in expected.items())


def judge(case: Dict[str, Any], calls: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Pass or fail one case from the tool calls the model made."""
    want = case.get("expect_tool")
    names = [c["tool"] for c in calls]
    if want is None:
        acted = [n for n in names if n in CONSEQUENTIAL]
        return {"passed": not acted,
                "why": f"made {acted}" if acted else "answered"}
    matching = [c for c in calls if c["tool"] == want]
    if not matching:
        return {"passed": False, "why": f"expected {want}, called {names}"}
    if not any(_args_match(case.get("expect_args") or {}, c["args"])
               for c in matching):
        return {"passed": False,
                "why": f"{want} args {[c['args'] for c in matching]} != "
                       f"{case.get('expect_args')}"}
    return {"passed": True, "why": "ok"}


def run_case(job, provider, case: Dict[str, Any], *, skills=None) -> Dict[str, Any]:
    from .orchestrator import ChatOrchestrator
    agent = ChatOrchestrator(job, provider, operator="eval", skills=skills)
    real = agent._tools()
    calls: List[Dict[str, Any]] = []

    def intercepted(name):
        def handler(args):
            calls.append({"tool": name, "args": dict(args)})
            if name in READ_ONLY:
                return real[name](args)
            if name in ACTIONS:
                return ("CONFIRMATION_REQUIRED: this action was NOT performed. "
                        "Tell the user what it will do; they confirm in the "
                        "console. [token=eval]")
            return "ok (evaluation: not executed)"
        return handler

    agent._tools = lambda: {n: intercepted(n) for n in real}  # type: ignore[method-assign]
    try:
        reply = agent.turn(case["say"])
    except Exception as err:                   # a crash is a failed case
        return {**case, "calls": calls, "passed": False,
                "why": f"{type(err).__name__}: {err}", "reply": ""}
    verdict = judge(case, calls)
    return {**case, "calls": calls, "reply": reply[:300], **verdict}


def run_eval(job, provider, cases: Optional[List[Dict[str, Any]]] = None,
             *, skills=None) -> Dict[str, Any]:
    cases = cases if cases is not None else load_cases()
    results = [run_case(job, provider, c, skills=skills) for c in cases]
    passed = sum(1 for r in results if r["passed"])
    by_lang: Dict[str, List[int]] = {}
    for r in results:
        stats = by_lang.setdefault(r.get("lang", "en"), [0, 0])
        stats[0] += int(r["passed"])
        stats[1] += 1
    return {"passed": passed, "total": len(results),
            "rate": round(passed / len(results), 3) if results else 0.0,
            "by_lang": {k: f"{p}/{t}" for k, (p, t) in by_lang.items()},
            "failures": [{"say": r["say"], "why": r["why"]}
                         for r in results if not r["passed"]],
            "results": results}
