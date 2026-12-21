"""#63: the intake loop — profile, write a script, run it twice in the
sandbox with the vetted parsers and helpers, check semantically, retry
with the failed checks, deliver only what passes."""
from __future__ import annotations

from pathlib import Path

import pytest

from orbit8 import intake_agent as ia
from orbit8.sandbox import run_sandboxed
from orbit8.template_library import TemplateLibrary

openpyxl = pytest.importorskip("openpyxl")

ZH = [f"第{i}关：击败{i}个敌人" for i in range(1, 21)]
JA = [f"ステージ{i}：敵を{i}体倒す" for i in range(1, 21)]

WRONG_COLUMN = '''import sys
from orbit8_read import rows, emit
t = rows(sys.argv[1])
emit({"key": r[0], "text": r[2]} for r in t[2:])
'''
RIGHT = '''import sys
from orbit8_read import rows, emit
t = rows(sys.argv[1])
emit({"key": r[0], "text": r[1], "context": r[3]} for r in t[2:])
'''


@pytest.fixture()
def book(tmp_path: Path) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "UI"
    ws.append(["Localization export v3 — do not edit column A"])
    ws.merge_cells("A1:D1")
    ws.append(["ID", "中文", "日本語", "备注"])
    for i in range(20):
        ws.append([f"STAGE_{i + 1:02d}", ZH[i], JA[i], "按钮" if i % 5 == 0 else ""])
    ws.append(["STAGE_GOLD", "获得{0}金币", "{0}ゴールド獲得", ""])
    wb.create_sheet("说明").append(["这一页是说明，不用翻译"])
    path = tmp_path / "export.xlsx"
    wb.save(path)
    return path


class Scripted:
    """A provider that answers with the given scripts in turn."""
    name, model = "scripted", "v1"

    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.prompts = []

    def complete(self, system, user, **_kw):
        self.prompts.append(user)
        return self.scripts.pop(0)


def test_a_wrong_script_is_retried_with_the_rows_named(book, tmp_path):
    model = Scripted(WRONG_COLUMN, "```python\n" + RIGHT + "```")
    result = ia.write_adapter(model, book, source_lang="zh", targets=["ja"],
                              game="Demo", root=tmp_path)
    assert result.record.attempts == 2
    assert len(result.records) == 21
    assert result.records[0].text == ZH[0] and result.records[0].context == "按钮"
    assert result.report.passed and result.record.checks["passed"]
    # what the model saw: the profile, the reader's proposal, templates
    first, second = model.prompts
    assert "Sheet 'UI': 23 rows × 4 columns" in first
    assert "BUILT-IN READER'S PROPOSAL" in first
    assert "TEMPLATE intake-header-below-banner" in first
    assert "Translations into ja" in first
    # and on the retry, exactly what was wrong
    assert "YOUR PREVIOUS SCRIPT" in second
    assert "rows 3–22 of sheet 'UI' column C" in second


def test_crashing_script_feeds_back_the_error(book, tmp_path):
    model = Scripted("import requests\n", RIGHT)
    result = ia.write_adapter(model, book, source_lang="zh", targets=[],
                              root=tmp_path)
    assert result.record.attempts == 2
    assert "requests is not allowed" in model.prompts[1]


def test_gives_up_with_what_is_still_wrong(book, tmp_path):
    model = Scripted(WRONG_COLUMN, WRONG_COLUMN)
    with pytest.raises(ia.IntakeFailed, match="column C"):
        ia.write_adapter(model, book, source_lang="zh", targets=[],
                         root=tmp_path, max_attempts=2)


def test_a_stored_script_that_broke_is_revised_not_rewritten(book, tmp_path):
    model = Scripted(RIGHT)
    ia.write_adapter(model, book, source_lang="zh", targets=[], root=tmp_path,
                     start_from=WRONG_COLUMN)
    assert "YOUR PREVIOUS SCRIPT" in model.prompts[0]
    assert "column C" in model.prompts[0]


def test_operator_instruction_reaches_the_prompt(book, tmp_path):
    model = Scripted(RIGHT)
    ia.write_adapter(model, book, source_lang="zh", targets=[], root=tmp_path,
                     instruction="skip the 说明 sheet")
    assert "OPERATOR'S INSTRUCTION: skip the 说明 sheet" in model.prompts[0]


# ----------------------------------------------- templates actually run

def _template(tmp_path, tid):
    return TemplateLibrary(tmp_path).download(tid).data.decode("utf-8")


def test_header_template_reads_the_fixture_correctly(book, tmp_path):
    records, report = ia.test_script(
        _template(tmp_path, "intake-header-below-banner"), book, "zh")
    assert report.passed, report.feedback()
    assert {r.key for r in records} >= {"STAGE_01", "STAGE_GOLD"}


def test_key_value_and_xml_templates_run(tmp_path):
    kv = tmp_path / "strings.cfg"
    kv.write_text("# title screen\nUI_START = 开始游戏\nUI_QUIT\t退出\n",
                  encoding="utf-8")
    records, report = ia.test_script(
        _template(tmp_path, "intake-key-value-lines"), kv, "zh")
    assert [(r.key, r.text, r.context) for r in records] == [
        ("UI_START", "开始游戏", "title screen"), ("UI_QUIT", "退出", None)]
    xml = tmp_path / "text.xml"
    xml.write_text('<texts><entry id="A">开始<b>游戏</b></entry>'
                   '<entry id="B">退出</entry></texts>', encoding="utf-8")
    records, _ = ia.test_script(_template(tmp_path, "intake-xml-elements"),
                                xml, "zh")
    assert [(r.key, r.text) for r in records] == [("A", "开始<b>游戏</b>"),
                                                  ("B", "退出")]


def test_sandbox_allows_vetted_parsers_and_refuses_network(tmp_path):
    f = tmp_path / "x.txt"
    f.write_text("hi")
    ok = run_sandboxed("import openpyxl, xlrd, yaml, defusedxml; print('ok')",
                       f, packages=True)
    assert ok.ok and ok.stdout.strip() == "ok"
    for code in ("import socket", "import urllib.request",
                 "from http import client", "import subprocess",
                 "import requests"):
        r = run_sandboxed(code, f, packages=True)
        assert not r.ok and "not allowed in an intake script" in r.stderr, code
    # without packages=True nothing changes for the old adapter writer
    assert not run_sandboxed("import openpyxl", f).ok


def test_rows_filtered_by_a_column_are_a_filter_not_a_gap(tmp_path):
    """#63 'done when': rows filtered by a column. The skipped rows are
    exactly the Type = Debug ones, so coverage passes and says so."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Speaker", "Type", "Text"])
    for i in range(30):
        npc = i % 3 != 0
        ws.append([f"NPC{i}", "NPC" if npc else "Debug",
                   f"第{i}句台词" if npc else f"调试{i}"])
    path = tmp_path / "lines.xlsx"
    wb.save(path)
    records, report = ia.test_script(
        _template(tmp_path, "intake-rows-filtered"), path, "zh")
    assert len(records) == 20 and records[0].context == "NPC"
    assert report.passed, report.feedback()
    coverage = next(c for c in report.checks if c.name == "coverage")
    assert "skipped as filtered: 10 row(s) of sheet 'Sheet' where column B is 'Debug'" in coverage.message
