"""#62: a structural profile of a source file, and semantic checks that
fail with the rows involved when an extraction is wrong."""
from __future__ import annotations

from pathlib import Path

import pytest

from orbit8.intake_checks import (check_extraction, builtin_reading, profile,
                                  profile_text, ranges, script_of)

openpyxl = pytest.importorskip("openpyxl")

ZH = [f"第{i}关：击败{i}个敌人" for i in range(1, 21)]
JA = [f"ステージ{i}：敵を{i}体倒す" for i in range(1, 21)]


@pytest.fixture()
def book(tmp_path: Path) -> Path:
    """Banner row, a header, ids / 中文 / 日本語 / 备注, a placeholder row,
    and a notes sheet: the kind of layout the built-in reader is unsure of."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "UI"
    ws.append(["Localization export v3 — do not edit column A"])
    ws.merge_cells("A1:D1")
    ws.append(["ID", "中文", "日本語", "备注"])
    for i in range(20):
        ws.append([f"STAGE_{i + 1:02d}", ZH[i], JA[i], "按钮" if i % 5 == 0 else ""])
    ws.append(["STAGE_GOLD", "获得{0}金币", "{0}ゴールド獲得", ""])
    notes = wb.create_sheet("说明")
    notes.append(["这一页是说明，不用翻译"])
    path = tmp_path / "export.xlsx"
    wb.save(path)
    return path


def _rows(texts, start=1, prefix="STAGE_"):
    return [{"key": f"{prefix}{i:02d}", "text": t}
            for i, t in enumerate(texts, start)]


def _correct():
    return _rows(ZH) + [{"key": "STAGE_GOLD", "text": "获得{0}金币"}]


def _failed(report):
    return {c.name: c for c in report.failed()}


# ------------------------------------------------------------- profile

def test_workbook_profile_shows_sheets_windows_and_merged(book):
    info = profile(book)
    assert info["kind"] == "workbook"
    ui = info["sheets"][0]
    assert (ui["sheet"], ui["rows"], ui["columns"]) == ("UI", 23, 4)
    assert info["merged"]["UI"] == ["A1:D1"]
    text = profile_text(info)
    assert "Sheet 'UI': 23 rows × 4 columns" in text
    assert "row 2: ID | 中文 | 日本語 | 备注" in text
    assert "Sheet '说明'" in text


def test_xml_and_text_profiles(tmp_path):
    xml = tmp_path / "strings.xml"
    xml.write_text('<resources><string name="a">A</string>'
                   '<string name="b">B</string><plurals name="p">'
                   '<item quantity="one">x</item></plurals></resources>',
                   encoding="utf-8")
    tree = profile(xml)["tree"]
    assert tree["root"] == "resources"
    paths = {p["path"]: p for p in tree["paths"]}
    assert paths["/resources/string"]["count"] == 2
    assert paths["/resources/string"]["attributes"] == ["name"]
    txt = tmp_path / "lines.dat"
    txt.write_text('"A" = "Start";\n"B" = "Quit, now";\n', encoding="utf-8")
    info = profile(txt)
    assert info["kind"] == "text" and info["encoding"] == "utf-8"
    assert info["patterns"][0]["count"] == 2


# -------------------------------------------------------------- checks

def test_the_right_extraction_passes_everything(book):
    report = check_extraction(_correct(), path=book, source_lang="zh",
                              second_run=_correct())
    assert report.passed, report.feedback()


def test_wrong_column_names_the_rows_and_column(book):
    report = check_extraction(_rows(JA), path=book, source_lang="zh")
    script = _failed(report)["source script"]
    assert "20 of 20 texts are Japanese" in script.message
    assert "rows 3–22 of sheet 'UI' column C" in script.message
    assert "wrong column" in script.message


def test_header_row_extracted_is_named(book):
    records = [{"key": "H", "text": "中文"}] + _correct()
    check = _failed(check_extraction(records, path=book,
                                     source_lang="zh"))["no headers or blanks"]
    assert "'中文' from sheet 'UI' row 2" in check.message


def test_partial_extraction_names_the_missing_rows(book):
    report = check_extraction(_rows(ZH[:10]), path=book, source_lang="zh")
    coverage = _failed(report)["coverage"]
    assert "11 of 21 non-empty cells" in coverage.message
    assert "rows 13–23 of sheet 'UI' column B" in coverage.message


def test_unstable_keys_and_lost_placeholders(book):
    shuffled = [{"key": f"ROW_{i}", "text": t} for i, t in
                enumerate(reversed([r["text"] for r in _correct()]))]
    keys = _failed(check_extraction(_correct(), path=book, source_lang="zh",
                                    second_run=shuffled))["keys unique and stable"]
    assert "changed between two runs" in keys.message
    lost = _correct()[:-1] + [{"key": "STAGE_GOLD", "text": "获得金币"}]
    tokens = _failed(check_extraction(lost, path=book, source_lang="zh"))[
        "placeholders and tags intact"]
    assert "'获得{0}金币'" in tokens.examples[0]


def test_disagreeing_with_the_built_in_reader(book):
    builtin = builtin_reading(book, "zh")
    # the built-in reader picks the 中文 column of this layout
    assert builtin and {r.text for r in builtin} >= set(ZH)
    report = check_extraction(_rows(JA), path=book, source_lang="zh",
                              builtin=builtin)
    assert "agrees with the built-in reader" in _failed(report)


def test_feedback_is_a_retry_message(book):
    report = check_extraction(_rows(JA[:5]), path=book, source_lang="zh")
    text = report.feedback()
    assert text.startswith("- source script:")
    assert "e.g. STAGE_01:" in text


def test_helpers():
    assert ranges([3, 4, 5, 9, 11, 12]) == "3–5, 9, 11–12"
    assert script_of("ステージ1：敵を倒す") == "Kana"
    assert script_of("第1关：击败敌人") == "Han"
    assert script_of("Deal {0} damage") == "Latin"
    assert script_of("12345") is None
