"""Direct operator edits to a T1 glossary."""
import json
from pathlib import Path

import openpyxl

from orbit8.glossary_edit import (TermEdit, apply_edits,
                                  edit_glossary_file, parse_term_arg)

BASE = {
    "metadata": {"game": "测试", "locale": "en",
                 "family_rules": {"石化": {"translation":
                                           "Petrification"}}},
    "terms": {
        "舰队": {"translation": "Fleet", "type": "decision",
                 "locked": True, "evidence": "M-04"},
        "飞艇": {"translation": "Airship", "type": "mined-llm",
                 "locked": False, "evidence": "corpus ×32",
                 "category": "Item"},
        "狼人": {"translation": "Werewolf", "type": "mined",
                 "locked": False, "evidence": "corpus ×23"},
        "石化陷阱": {"translation": "Petrifying Trap",
                     "type": "mined", "locked": False,
                     "evidence": "corpus ×2"},
    }}


def _fresh() -> dict:
    return json.loads(json.dumps(BASE))


def test_parse_term_arg_forms():
    assert parse_term_arg("任务=Mission").zh == "任务"
    multi = parse_term_arg("飞艇/舰队=Fleet")
    assert multi.zh == "飞艇/舰队" and multi.en == "Fleet"
    rename = parse_term_arg("狼人>深渊行者=Abyss Walker")
    assert rename.zh == "深渊行者" and rename.zh_old == "狼人"


def test_add_new_term_locks_it():
    g = _fresh()
    result = apply_edits(g, [TermEdit(zh="BOSS", en="Boss")],
                         origin="operator 2026-08-03")
    entry = g["terms"]["BOSS"]
    assert entry["locked"] and entry["type"] == "operator"
    assert entry["evidence"] == "operator 2026-08-03"
    assert result.added == [{"zh": "BOSS", "en": "Boss"}]
    assert list(g["terms"])[0] in ("BOSS", "舰队")     # locked sort first


def test_overwrites_unlocked_records_previous():
    g = _fresh()
    result = apply_edits(g, [TermEdit(zh="飞艇", en="Fleet")],
                         origin="op")
    entry = g["terms"]["飞艇"]
    assert entry["locked"] and entry["translation"] == "Fleet"
    assert entry["supersedes_rendering"] == "Airship"
    assert entry["category"] == "Item"          # metadata carried
    assert result.overwritten[0]["was"] == "Airship"


def test_locked_conflict_needs_force():
    g = _fresh()
    result = apply_edits(g, [TermEdit(zh="舰队", en="Armada")],
                         origin="op")
    assert g["terms"]["舰队"]["translation"] == "Fleet"   # untouched
    assert result.conflicts[0]["current"] == "Fleet"
    assert not result.wrote

    g2 = _fresh()
    forced = apply_edits(g2, [TermEdit(zh="舰队", en="Armada")],
                         origin="op", force=True)
    assert g2["terms"]["舰队"]["translation"] == "Armada"
    assert forced.overwritten and forced.wrote


def test_identical_locked_edit_is_noop():
    g = _fresh()
    result = apply_edits(g, [TermEdit(zh="舰队", en="Fleet")],
                         origin="op")
    assert result.unchanged and not result.conflicts and not result.wrote


def test_aliases_and_rename_retire():
    g = _fresh()
    result = apply_edits(
        g, [TermEdit(zh="深渊行者", en="Abyss Walker",
                     zh_old="狼人")], origin="op")
    assert g["terms"]["深渊行者"]["supersedes"] == "狼人"
    assert "狼人" not in g["terms"]                    # retired
    assert result.retired[0]["was"] == "Werewolf"

    # 飞艇/舰队=Fleet: 飞艇 (unlocked Airship) is overwritten and becomes
    # canonical; 舰队 already rules Fleet → left untouched as unchanged,
    # never re-stamped just to add an alias marker
    g2 = _fresh()
    multi = apply_edits(g2, [TermEdit(zh="飞艇/舰队", en="Fleet")],
                        origin="op")
    assert g2["terms"]["飞艇"]["translation"] == "Fleet"
    assert g2["terms"]["飞艇"]["supersedes_rendering"] == "Airship"
    assert [u["zh"] for u in multi.unchanged] == ["舰队"]

    # a genuinely new alias does get the marker
    g3 = _fresh()
    apply_edits(g3, [TermEdit(zh="任务/委托", en="Mission")], origin="op")
    assert g3["terms"]["委托"]["alias_of"] == "任务"


def test_family_rule_recheck_and_file_roundtrip(tmp_path: Path):
    path = tmp_path / "glossary_terms.json"
    path.write_text(json.dumps(BASE, ensure_ascii=False),
                    encoding="utf-8")
    glossary, result, backup = edit_glossary_file(
        path, [TermEdit(zh="任务", en="Mission")], origin="op",
        backup_stamp="20260803")
    # backup kept, json + xlsx both refreshed
    assert backup and backup.exists()
    assert json.loads(path.read_text())["terms"]["任务"]["locked"]
    book = openpyxl.load_workbook(tmp_path / "glossary_terms.xlsx")
    zh_col = [r[0] for r in book["Glossary"].iter_rows(min_row=2,
                                                       values_only=True)]
    assert "任务" in zh_col
    assert "Family Rules 术语族" in book.sheetnames
    # unlocked member still violates the 石化 family rule → flagged
    assert any(f["zh"] == "石化陷阱" for f in result.flagged)


def test_unify_declares_a_source_variant_group():
    """Messy source: 飞艇 and 舰队 are the same thing; both must render
    as Fleet, and the variant must keep its entry so the LQA gate still
    matches those source strings."""
    from orbit8.glossary_check import check_glossary
    from orbit8.glossary_edit import unify_terms
    g = _fresh()
    summary = unify_terms(g, "舰队", ["飞艇"], origin="2026-08-05")
    assert summary["variants"] == ["飞艇"]
    assert g["terms"]["舰队"]["locked"] and \
        g["terms"]["舰队"]["translation"] == "Fleet"
    variant = g["terms"]["飞艇"]
    assert variant["translation"] == "Fleet"      # normalized
    assert variant["variant_of"] == "舰队"          # and declared
    assert variant["locked"]                        # gate-enforced
    # the checker now sees a declared group, not a contradiction
    report = check_glossary(g)
    assert not report.blocked
    assert any(i.kind == "source_variants" for i in report.issues)


def test_unify_can_retire_an_obsolete_spelling():
    from orbit8.glossary_edit import unify_terms
    g = _fresh()
    summary = unify_terms(g, "舰队", ["飞艇"], origin="x", keep=False)
    assert summary["retired"] == ["飞艇"]
    assert "飞艇" not in g["terms"]
    assert g["terms"]["舰队"]["supersedes"] == "飞艇"


def test_unify_reports_unknown_variants_and_needs_a_head():
    import pytest
    from orbit8.glossary_edit import unify_terms
    g = _fresh()
    summary = unify_terms(g, "舰队", ["飞艇", "运输队"], origin="x")
    assert summary["missing"] == ["运输队"]
    with pytest.raises(KeyError):
        unify_terms(g, "全新词", ["飞艇"], origin="x")
    # …unless a translation is supplied to create it
    out = unify_terms(g, "全新词", ["飞艇"], translation="Brand New",
                      origin="x")
    assert out["translation"] == "Brand New"
