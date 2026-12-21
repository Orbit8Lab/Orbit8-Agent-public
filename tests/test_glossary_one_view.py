"""#168: one glossary view, the same verdict everywhere.

One glossary — a declared form, an approved variant, a forced
capitalization, a preferred (unlocked) term and a forbidden rendering — is
run through every place that reads it: the translator's brief, the T1 gate,
LQA, TM reuse (`tm_files.clashes`), and the post-editing editor (QA, the
terms panel and TM match warnings). Each must reach the same verdict.
"""
from __future__ import annotations

import pytest

from orbit8 import tm_files
from orbit8.gate_checks import GateConfig, glossary_breaches, run_gate
from orbit8.glossary import Glossary, render_brief
from orbit8.graphs.lqa import LQAConfig, LQAContext, run_lqa_stage
from orbit8.memory import RunDB
from orbit8.pe import qa as pe_qa
from orbit8.po_scan import _seed
from orbit8.schemas import BugType

SRC, LOC = "zh", "en"

GLOSSARY = Glossary.from_layers("G", LOC, t1={
    "terms": {
        "合成": {"translation": "Crafting", "locked": True,
                 "forms": {"verb": "craft"}},
        "法力": {"translation": "Mana", "locked": True, "variants": ["MP"]},
        "裂隙": {"translation": "Rift", "locked": True, "case": "exact"},
        "传送": {"translation": "Warp", "locked": True},
        "公会": {"translation": "Guild", "locked": False},
    },
    "forbidden": [{"term": "传送", "text": "Teleport"}]})

#: (source, target, what the glossary wants where the target breaks it)
CASES = [
    ("用于合成", "Used to craft", {}),                       # declared form
    ("恢复法力", "Restores MP", {}),                         # approved variant
    ("恢复法力", "Restores health", {"法力": "Mana"}),
    ("进入裂隙", "Enter the Rift", {}),
    ("进入裂隙", "Enter the rift", {"裂隙": "Rift"}),        # forced case
    ("使用传送", "Use Warp", {}),
    ("使用传送", "Use Teleport", {"传送": 'Warp; not "Teleport"'}),
    ("加入公会", "Join the clan", {}),                        # preferred only
]
PREFERRED = ("加入公会", "Join the clan")


def _cfg() -> GateConfig:
    return pe_qa.gate_config(GLOSSARY, source_lang=SRC, locale=LOC)


def _high_terms(findings) -> bool:
    return any(f.bug_type is BugType.TERMINOLOGY and f.severity.value == "high"
               for f in findings)


@pytest.mark.parametrize("source, target, wanted", CASES)
def test_reuse_qa_truth_and_editor_warnings_agree(source, target, wanted):
    cfg = _cfg()
    assert glossary_breaches(source, target, cfg) == wanted
    assert tm_files.clashes(source, target, cfg, LOC) == wanted
    segment = {"uid": "u", "source": source, "domain": "ui"}
    assert pe_qa.tm_breaks(GLOSSARY, segment, target, source_lang=SRC,
                           locale=LOC) == wanted


@pytest.mark.parametrize("source, target, wanted", CASES)
def test_the_gate_and_the_editor_qa_agree(source, target, wanted):
    findings = run_gate("k", source, target, _cfg())
    assert _high_terms(findings) == bool(wanted)
    editor = pe_qa.check({"uid": "u", "source": source, "domain": "ui"},
                         target, kind="sentence", source_lang=SRC,
                         locale=LOC, glossary=GLOSSARY)
    assert any(f["bug_type"] == "terminology" and f["severity"] == "high"
               for f in editor) == bool(wanted)
    terms = pe_qa.segment_terms(GLOSSARY, {"source": source}, target,
                                source_lang=SRC, locale=LOC)
    broken = {t["term"] for t in terms if t["locked"] and not t["in_target"]}
    assert broken == {t for t in wanted
                      if t in GLOSSARY.locked_map(locked_only=True)}


def test_a_preferred_term_is_confirmed_not_a_locked_defect():
    source, target = PREFERRED
    findings = [f for f in run_gate("k", source, target, _cfg())
                if f.bug_type is BugType.TERMINOLOGY]
    assert [f.severity.value for f in findings] == ["medium"]
    assert "not locked" in findings[0].message
    assert "Locked term" not in findings[0].message


def test_lqa_reaches_the_same_verdicts(tmp_path):
    db = RunDB(tmp_path / "scan.db")
    _seed(db, [(f"K{i}", s, t, "") for i, (s, t, _) in enumerate(CASES)])
    cfg = LQAConfig(game="G", source_lang=SRC, locale=LOC,
                    deterministic_only=True, full_scan=True, gate=_cfg())
    run_lqa_stage(LQAContext(provider=None, cfg=cfg, run_db=db, tm=None,
                             glossary=GLOSSARY), "j")
    by_target = {r["target"]: r["findings"] for r in db.all_segments()}
    for source, target, wanted in CASES:
        assert _high_terms(by_target[target]) == bool(wanted), (
            source, target, by_target[target])


def test_the_brief_says_what_the_checks_enforce():
    brief = render_brief(GLOSSARY.brief_for([s for s, _, _ in CASES]))
    assert "verb: craft" in brief
    assert "also accepted: MP" in brief
    assert "[EXACT CAPITALIZATION" in brief
    assert '"Teleport"' in brief.split("NEVER USE")[1]
    preferred = brief.split("Preferred renderings")[1]
    assert '"公会" → "Guild"' in preferred and "MEDIUM" in preferred
