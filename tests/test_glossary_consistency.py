"""#166: the glossary means the same thing everywhere it is read.

- terms that differ only in capitalization are one term (a preferred "rift"
  no longer replaces the locked "Rift");
- a term's declared forms, approved variants and forced capitalization
  reach the gate, the LQA checks and TM reuse alike;
- a TM pair the glossary refused, or one uploaded only as a reference, is
  never QA truth;
- the consistency check resolves nested terms by longest match, as the
  gate and the brief do;
- the glossary a client approved for a game is remembered for their next
  job of that game;
- the review workbook's "Force capitalization" column round-trips.
"""
from __future__ import annotations

import json
from pathlib import Path

import openpyxl
import pytest

from orbit8 import glossary_memory
from orbit8 import glossary_table as gt
from orbit8.controller import Job
from orbit8.gate_checks import GateConfig, glossary_breaks, run_gate
from orbit8.glossary import Glossary, merge_case_variants, render_brief
from orbit8.graphs.asset import build_t1_from_delta
from orbit8.graphs.lqa import LQAConfig, LQAContext, run_lqa_stage
from orbit8.memory import RunDB, TranslationMemory
from orbit8.po_scan import _seed
from orbit8.references import row_case, row_status
from orbit8.schemas import BugType, GlossaryDelta, IntakeBrief, TermProposal
from orbit8.style_defaults import default_guide, without_checks
from orbit8.style_guide import StyleGuide, StyleRule, check_mechanical

LOC = "zh-CN"


def _gate(glossary: Glossary, source="en", target=LOC) -> GateConfig:
    return GateConfig(source_lang=source, target_lang=target,
                      **glossary.gate_terms())


def _lqa(tmp_path, entries, glossary, tm_pairs=()):
    db = RunDB(tmp_path / "scan.db")
    _seed(db, entries)
    tm = TranslationMemory(tmp_path / "tm.db")
    for pair in tm_pairs:
        source, target, origin, *rest = pair
        tm.store(source, target, LOC, origin=origin, **(rest[0] if rest else {}))
    cfg = LQAConfig(game="G", source_lang="en", locale=LOC,
                    deterministic_only=True, full_scan=True,
                    gate=_gate(glossary))
    run_lqa_stage(LQAContext(provider=None, cfg=cfg, run_db=db, tm=tm,
                             glossary=glossary), "j")
    return {r["text"]: r["findings"] for r in db.all_segments()}


# ------------------------------------------------- capitalization variants

def test_a_preferred_lowercase_variant_does_not_replace_the_locked_term():
    g = Glossary.from_layers("G", LOC, t1={"terms": {
        "Rift": {"translation": "裂隙", "locked": True},
        "rift": {"translation": "裂缝", "locked": False}}})
    assert g.locked_map().get("Rift") == "裂隙"
    assert "rift" not in g.locked_map()
    assert run_gate("k", "Enter the Rift.", "进入裂隙。", _gate(g)) == []
    assert g.case_notes and g.case_notes[0]["reason"] == "locked over preferred"


def test_case_variants_merge_and_disagreements_are_reported():
    same, notes = merge_case_variants({
        "Mana": {"translation": "法力"},
        "mana": {"translation": "法力", "locked": True}})
    assert list(same) == ["Mana"] and same["Mana"]["locked"] and notes == []

    kept, notes = merge_case_variants({
        "Rift": {"translation": "裂隙", "locked": True},
        "RIFT": {"translation": "裂口", "locked": True}})
    assert kept == {"Rift": {"translation": "裂隙", "locked": True}}
    assert [n["dropped_term"] for n in notes] == ["RIFT"]


# -------------------------------------- forms, variants and forced case

def test_the_gate_accepts_a_declared_form_and_an_approved_variant():
    g = Glossary.from_layers("G", "en", t1={"terms": {
        "合成": {"translation": "Crafting", "locked": True,
                 "forms": {"verb": "craft"}},
        "法力": {"translation": "Mana", "locked": True,
                 "variants": ["MP"]}}})
    cfg = _gate(g, source="zh", target="en")
    for source, target in [("用于合成", "Used to craft"),
                           ("恢复法力", "Restores MP")]:
        findings = run_gate("k", source, target, cfg)
        assert not [f for f in findings if f.bug_type is BugType.TERMINOLOGY]
    assert glossary_breaks("恢复法力", "Restores health", cfg) == ["法力"]


def test_forced_capitalization_is_enforced_and_the_default_is_not():
    loose = Glossary.from_layers("G", "en", t1={"terms": {
        "裂隙": {"translation": "Rift", "locked": True}}})
    exact = Glossary.from_layers("G", "en", t1={"terms": {
        "裂隙": {"translation": "Rift", "locked": True, "case": "exact"}}})
    lower = "Step into the rift"
    assert glossary_breaks("进入裂隙", lower, _gate(loose, "zh", "en")) == []
    assert glossary_breaks("进入裂隙", lower,
                           _gate(exact, "zh", "en")) == ["裂隙"]
    assert glossary_breaks("进入裂隙", "Step into the Rift",
                           _gate(exact, "zh", "en")) == []
    # only non-default capitalization travels in the gate config
    assert loose.gate_terms()["term_case"] == {}
    assert exact.gate_terms()["term_case"] == {"裂隙": "exact"}
    marker = "[EXACT CAPITALIZATION"
    assert marker in render_brief(exact.brief_for(["进入裂隙"]))
    assert marker not in render_brief(loose.brief_for(["进入裂隙"]))


@pytest.mark.parametrize("cell, status, case", [
    ("Approved, exact case", "locked", "exact"),
    ("keep case", None, "exact"),               # not "keep" (= DNT)
    ("locked / case-sensitive", "locked", "exact"),
    ("确认 区分大小写", "locked", "exact"),
    ("keep", "dnt", None),
    ("preferred", "preferred", None),
])
def test_status_cells_that_force_capitalization(cell, status, case):
    assert row_case(cell) == case
    assert row_status(cell) == status


# ------------------------------------------------------- QA truth (TM)

def test_a_tm_pair_the_glossary_refused_is_not_lqa_truth(tmp_path):
    g = Glossary.from_layers("G", LOC, t1={"terms": {
        "Guild": {"translation": "公会", "locked": True}}})
    found = _lqa(tmp_path,
                 [("GUILD_TALK", "Talk to the Guild master.",
                   "和公会会长谈谈。", "")], g,
                 tm_pairs=[("Talk to the Guild master.", "和行会会长谈谈。",
                            "client")])
    assert found["Talk to the Guild master."] == []


def test_a_reference_or_clashing_pair_is_no_example_and_no_truth(tmp_path):
    tm = TranslationMemory(tmp_path / "tm.db")
    tm.store("Start Game", "开始游戏", LOC, origin="client", trust="locked")
    tm.store("Options", "选项", LOC, origin="client", trust="reuse")
    tm.store("Settings", "设定", LOC, origin="client", trust="reference")
    tm.store("Guild", "行会", LOC, origin="client", trust="locked",
             clash=True)
    # truth: a person's edit, or a client file the lead locked, unrefused
    assert set(tm.rendering_map(LOC, truth_only=True)) == {"Start Game"}
    assert set(tm.rendering_map(LOC)) == {"Start Game", "Options",
                                          "Settings", "Guild"}
    # examples: anything but a reference file or a refused pair
    assert {s for s, _ in tm.examples(LOC, limit=9)} == {"Start Game",
                                                         "Options"}


# --------------------------------------------------------- longest match

def test_term_consistency_respects_longest_match(tmp_path):
    g = Glossary.from_layers("G", LOC, t1={"terms": {
        "Dragon Slayer": {"translation": "屠龙者", "locked": True},
        "Dragon": {"translation": "巨龙", "locked": True}}})
    found = _lqa(tmp_path, [
        ("Q1", "Defeat the Dragon Slayer in the arena.",
         "在竞技场击败屠龙者。", ""),
        ("Q2", "A Dragon guards the cave.", "一头巨龙守卫着洞穴。", "")], g)
    assert found["Defeat the Dragon Slayer in the arena."] == []
    assert found["A Dragon guards the cave."] == []


# ---------------------------------------------------- style guide checks

def test_forbid_chars_ignores_placeholders_and_numbers():
    guide = StyleGuide(source_lang="en", target_lang=LOC, rules=[StyleRule(
        id="X", text="full-width punctuation", enforcement="mechanical",
        check="forbid_chars", value=",")])
    for target in ["获得{0},{1}金币", "价格1,000金币", "按Ctrl+C,Ctrl+V复制",
                   "<b>a,b</b>完成"]:
        assert check_mechanical(guide, "s", target) == [], target
    assert check_mechanical(guide, "s", "你好,世界")
    assert check_mechanical(guide, "s", "版本v1.2,已更新")   # prose comma


def test_starter_guides_add_no_mechanical_checks_when_used_as_fallback():
    guide = without_checks(default_guide("zh", "en"))
    assert guide.rules and not guide.mechanical(None)
    rule = next(r for r in default_guide("zh", "en").rules
                if r.id == "ZH-EN-11")
    assert rule.domains == []                    # every kind of string


# ---------------------------------------------------------- glossary memory

def test_memory_merges_under_client_files_and_reports_disagreement():
    memory = {"job_id": "old", "version": 2, "terms": {
        "Rift": {"translation": "裂隙", "locked": True},
        "Guild": {"translation": "公会", "locked": True},
        "Blank": {"translation": ""}}}
    extracted = {"rift": {"translation": "裂缝"},
                 "guild": {"translation": "行会",
                           "source": "client glossary terms.xlsx"}}
    merged, count = glossary_memory.merge(extracted, memory)
    assert count == 1                                  # Rift only
    assert merged["Rift"]["source"] == "glossary memory old v2"
    assert "rift" not in merged and "Blank" not in merged
    assert merged["guild"]["translation"] == "行会"    # client file wins

    after = {**merged, "Rift": {"translation": "裂口",
                                "source": "client glossary new.xlsx"}}
    assert glossary_memory.disagreements(merged, after) == [{
        "term": "Rift", "remembered": "裂隙", "now": "裂口",
        "file": "new.xlsx", "from": "glossary memory old v2"}]


DELTA = GlossaryDelta(new_terms=[
    TermProposal(term="Rift", type="place", frequency=2,
                 proposed={LOC: "裂缝"}, context_sample="Enter the Rift.")])


def _to_g1(root: Path, job_id: str) -> Job:
    src = root / f"{job_id}.json"
    src.write_text(json.dumps({"K1": "Enter the Rift.", "K2": "Close it"}))
    job = Job.init(root / "jobs", job_id,
                   intake=IntakeBrief(game="Rift Runners", source_lang="en",
                                      target_locales=[LOC]),
                   source_files=[str(src)])
    for _ in range(20):
        stage = job.derive()
        if stage.gate == "G0":
            job.approve("G0", by="t")
        elif stage.gate:
            break
        else:
            job.next_step(None, dry_run=True)
    assert job.derive().gate == "G1"
    return job


def _staged(job: Job) -> dict:
    return json.loads((job.store.stage_dir(3) / f"t1.{LOC}.staged.json")
                      .read_text(encoding="utf-8"))["terms"]


def test_an_approved_glossary_is_remembered_for_the_next_job(tmp_path):
    first = _to_g1(tmp_path, "first")
    staged = first.store.stage_dir(3) / f"t1.{LOC}.staged.json"
    staged.write_text(json.dumps({"terms": {
        "Rift": {"translation": "裂隙", "locked": True, "case": "exact"}}},
        ensure_ascii=False), encoding="utf-8")
    first.approve("G1", by="lead")
    second = _to_g1(tmp_path, "second")
    memory = glossary_memory.recall(second, LOC)
    assert memory and memory["job_id"] == "first"
    assert memory["terms"]["Rift"]["translation"] == "裂隙"
    assert glossary_memory.recall(first, LOC) is None   # never its own

    # the next job's glossary step brought it in, tagged, case and all
    rift = _staged(second)["Rift"]
    assert rift["translation"] == "裂隙" and rift.get("case") == "exact"
    assert rift["source"] == "glossary memory first v1"
    health = json.loads((second.store.stage_dir(3) / f"health.{LOC}.json")
                        .read_text(encoding="utf-8"))
    assert "glossary_memory" in json.dumps(health)

    # and it wins over what extraction proposes for the same word
    t1, n = glossary_memory.merge(build_t1_from_delta(DELTA, LOC), memory)
    assert n == 1 and t1["Rift"]["translation"] == "裂隙"


# --------------------------------------------- review workbook round-trip

def test_force_capitalization_round_trips_through_the_review(tmp_path):
    job = _to_g1(tmp_path, "rev")
    staged = job.store.stage_dir(3) / f"t1.{LOC}.staged.json"
    staged.write_text(json.dumps({"terms": {
        "Rift": {"translation": "裂隙", "locked": True},
        "Guild": {"translation": "公会", "locked": True, "case": "exact"}}},
        ensure_ascii=False), encoding="utf-8")
    job._write_glossary_tables()
    review = job.store.stage_dir(3) / gt.REVIEW_FILE
    book = openpyxl.load_workbook(review)
    sheet = book[gt.SHEET]
    header = [c.value for c in sheet[1]]
    col = header.index(gt.CASE_HEADER)
    rows = {r[0].value: r for r in sheet.iter_rows(min_row=2)}
    assert rows["Guild"][col].value == "Yes"
    assert not rows["Rift"][col].value
    rows["Rift"][col].value = "Yes"
    rows["Guild"][col].value = None
    book.save(tmp_path / "filled.xlsx")
    job.import_glossary_review(tmp_path / "filled.xlsx", by="lead")
    # the upload itself is archived, not a staged JSON under an .xlsx name
    archived = sorted((job.store.job_dir / "glossary-imports").glob("*.xlsx"))
    assert archived[-1].read_bytes() == (tmp_path / "filled.xlsx").read_bytes()
    terms = _staged(job)
    assert terms["Rift"].get("case") == "exact"
    assert "case" not in terms["Guild"]


def test_a_review_without_the_capitalization_column_is_accepted(tmp_path):
    job = _to_g1(tmp_path, "old")
    review = job.store.stage_dir(3) / gt.REVIEW_FILE
    book = openpyxl.load_workbook(review)
    sheet = book[gt.SHEET]
    header = [c.value for c in sheet[1]]
    sheet.delete_cols(header.index(gt.CASE_HEADER) + 1)
    book.save(tmp_path / "old.xlsx")
    record = job.import_glossary_review(tmp_path / "old.xlsx", by="lead")
    assert record["changed"] == 0
