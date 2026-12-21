"""Built-in source readers (source_formats.py): every format a client sends
reads deterministically into SourceString records."""
from __future__ import annotations

from pathlib import Path

import pytest

from orbit8 import source_formats as sf
from orbit8.ingest import run_ingest


def _w(tmp_path: Path, name: str, text: str, encoding="utf-8") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding=encoding)
    return path


def _pairs(records):
    return [(r.key, r.text) for r in records]


# ------------------------------------------------------------- structured

def test_nested_json_flattens_to_dotted_keys(tmp_path):
    path = _w(tmp_path, "en.json", '{"menu": {"start": "Start", "quit": "Quit"},'
                                   ' "tips": ["Jump!", "Run!"], "count": 3, "empty": ""}')
    assert _pairs(sf.read_source(path)) == [
        ("menu.start", "Start"), ("menu.quit", "Quit"),
        ("tips[0]", "Jump!"), ("tips[1]", "Run!")]


def test_xliff_12_and_20(tmp_path):
    v12 = _w(tmp_path, "a.xlf", """<?xml version="1.0"?>
<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2"><file source-language="en">
<body><trans-unit id="ui.start" maxwidth="12"><source>Start <g id="1">now</g></source>
<target>开始</target><note>Title screen button</note></trans-unit>
<trans-unit id="ui.empty"><source></source></trans-unit></body></file></xliff>""")
    rec = sf.read_source(v12)
    assert [(r.key, r.text, r.context, r.max_len) for r in rec] == [
        ("ui.start", 'Start <g id="1">now</g>', "Title screen button", 12)]
    v20 = _w(tmp_path, "b.xliff", """<xliff version="2.0" xmlns="urn:oasis:names:tc:xliff:document:2.0" srcLang="en">
<file id="f"><unit id="u1"><segment><source>Hello</source></segment>
<segment><source> world</source></segment></unit></file></xliff>""")
    assert _pairs(sf.read_source(v20)) == [("u1", "Hello world")]


def test_tmx_picks_the_source_language(tmp_path):
    path = _w(tmp_path, "mem.tmx", """<tmx version="1.4"><header srclang="en"/><body>
<tu tuid="T1"><tuv xml:lang="zh-CN"><seg>开始</seg></tuv><tuv xml:lang="en-US"><seg>Start</seg></tuv></tu>
<tu><tuv xml:lang="en"><seg>Quit</seg></tuv></tu></body></tmx>""")
    assert _pairs(sf.read_source(path, source_lang="en")) == [("T1", "Start"), ("tu00002", "Quit")]
    assert sf.read_source(path, source_lang="zh")[0].text == "开始"


def test_ios_strings(tmp_path):
    path = _w(tmp_path, "Localizable.strings",
              '/* Title button */\n"START" = "Start \\"now\\"";\n"QUIT"="Quit\\nGame";\n',
              encoding="utf-16")
    rec = sf.read_source(path)
    assert [(r.key, r.text, r.context) for r in rec] == [
        ("START", 'Start "now"', "Title button"), ("QUIT", "Quit\nGame", None)]


def test_android_strings_xml(tmp_path):
    path = _w(tmp_path, "strings.xml", """<resources>
<string name="app_name" translatable="false">Orbit</string>
<string name="start">Don\\'t <b>stop</b></string>
<string-array name="days"><item>Mon</item><item>Tue</item></string-array>
<plurals name="lives"><item quantity="one">%d life</item><item quantity="other">%d lives</item></plurals>
</resources>""")
    assert _pairs(sf.read_source(path)) == [
        ("start", "Don't <b>stop</b>"), ("days[0]", "Mon"), ("days[1]", "Tue"),
        ("lives#one", "%d life"), ("lives#other", "%d lives")]


def test_resx_yaml_properties_ini(tmp_path):
    resx = _w(tmp_path, "R.resx", """<root><data name="Hello" xml:space="preserve">
<value>Hello</value><comment>greeting</comment></data>
<data name="Icon" type="System.Drawing.Bitmap"><value>AAA</value></data></root>""")
    assert [(r.key, r.text, r.context) for r in sf.read_source(resx)] == [
        ("Hello", "Hello", "greeting")]
    yml = _w(tmp_path, "en.yml", "en:\n  menu:\n    start: Start\n    quit: 'Quit'\n")
    assert _pairs(sf.read_source(yml)) == [("en.menu.start", "Start"), ("en.menu.quit", "Quit")]
    props = _w(tmp_path, "m.properties", "# button\nui.start = Start \\\n    Game\nui.quit: Quit\n")
    rec = sf.read_source(props)
    assert [(r.key, r.text, r.context) for r in rec] == [
        ("ui.start", "Start Game", "button"), ("ui.quit", "Quit", None)]
    ini = _w(tmp_path, "t.ini", "[Menu]\nStart=Start\n; note\nQuit=Quit\n")
    assert _pairs(sf.read_source(ini)) == [("Menu.Start", "Start"), ("Menu.Quit", "Quit")]


def test_malformed_files_say_what_is_wrong(tmp_path):
    with pytest.raises(sf.FormatError):
        sf.read_source(_w(tmp_path, "bad.json", "{not json"))
    with pytest.raises(sf.FormatError):
        sf.read_source(_w(tmp_path, "bad.xml", "<html><body/></html>"))
    with pytest.raises(sf.FormatError):
        sf.read_source(_w(tmp_path, "bad.xlsx", "PK not really"))


# ---------------------------------------------------------------- tabular

def _xlsx(tmp_path, sheets: dict) -> Path:
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    path = tmp_path / "strings.xlsx"
    wb.save(path)
    return path


def test_xlsx_with_recognisable_headers_reads_without_help(tmp_path):
    path = _xlsx(tmp_path, {"UI": [
        ["Notes for vendor"],                              # banner row
        ["String ID", "中文", "English", "备注", "Max Length"],
        ["UI_START", "开始游戏", "Start", "标题按钮", 10],
        ["UI_QUIT", "退出", "Quit", None, None],
        [None, None, None, None, None]]})
    report = sf.inspect(path, source_lang="zh")
    assert report["status"] == "ok" and report["count"] == 2
    sheet = report["sheets"][0]
    assert sheet["confidence"] == "high"
    assert sheet["proposed"] == {"sheet": "UI", "header_row": 2, "key": "String ID",
                                 "source": "中文", "context": ["备注"],
                                 "max_len": "Max Length"}
    rec = sf.read_source(path, source_lang="zh")
    assert [(r.key, r.text, r.context, r.max_len) for r in rec] == [
        ("UI_START", "开始游戏", "备注: 标题按钮", 10), ("UI_QUIT", "退出", None, None)]


def test_unsure_layout_needs_a_mapping_then_reads(tmp_path):
    path = _w(tmp_path, "dump.csv", "a,b,c\nx1,Hello there friend,1\nx2,Goodbye,2\n")
    report = sf.inspect(path, source_lang="en")
    assert report["status"] == "needs_mapping"
    assert report["sheets"][0]["confidence"] == "low"
    mapping = {"header_row": 1, "key": "a", "source": "b", "context": ["c"]}
    report = sf.inspect(path, mapping=mapping, source_lang="en")
    assert report["status"] == "ok" and report["count"] == 2
    assert report["sample"][0] == {"key": "x1", "text": "Hello there friend",
                                   "context": "c: 1"}


def test_headerless_tsv_and_row_keys(tmp_path):
    path = _w(tmp_path, "s.tsv", "开始游戏\n退出\n")
    proposed, confidence, reasons = sf.propose_mapping(
        sf.sheets_of(path)["s.tsv"], sheet=None, source_lang="zh")
    assert proposed.header_row == 0 and confidence == "low"
    rec = sf.read_source(path, mapping={"header_row": 0, "source": "Column A"})
    assert _pairs(rec) == [("ROW_00001", "开始游戏"), ("ROW_00002", "退出")]


def test_duplicate_keys_with_different_text_are_refused(tmp_path):
    path = _w(tmp_path, "d.csv", "key,source\nK1,Start\nK1,Start\nK1,Begin\n")
    with pytest.raises(sf.FormatError, match="rows 2 and 4"):
        sf.read_source(path, mapping={"key": "key", "source": "source"})


def test_csv_encodings(tmp_path):
    path = tmp_path / "gbk.csv"
    path.write_bytes("ID,原文\nA,开始\n".encode("gb18030"))
    assert _pairs(sf.read_source(path, source_lang="zh")) == [("A", "开始")]
    path16 = tmp_path / "u16.csv"
    path16.write_bytes("Key;Source\nB;Quit\n".encode("utf-16"))
    assert _pairs(sf.read_source(path16, source_lang="en")) == [("B", "Quit")]


def test_multi_sheet_workbook_keeps_sheets_apart(tmp_path):
    path = _xlsx(tmp_path, {
        "UI": [["Key", "Source"], ["TITLE", "Start"]],
        "Items": [["Key", "Source"], ["TITLE", "Sword"], ["SHIELD", "Shield"]]})
    assert sorted(_pairs(sf.read_source(path, source_lang="en"))) == [
        ("Items::TITLE", "Sword"), ("SHIELD", "Shield"), ("UI::TITLE", "Start")]


# ------------------------------------------------------------- multi-file

def test_run_ingest_merges_files_and_renames_clashing_keys(tmp_path):
    a = _w(tmp_path, "ui.json", '{"TITLE": "Start", "OK": "OK"}')
    b = _w(tmp_path, "items.csv", "Key,Source\nTITLE,Sword\nOK,OK\n")
    records, uniques, report = run_ingest([a, b], source_lang="en")
    assert sorted(r.key for r in records) == ["OK", "OK", "items.csv::TITLE",
                                              "ui.json::TITLE"]
    assert report.key_clashes == ["TITLE"]
    assert report.per_file == {str(a): 2, str(b): 2}
    ok = next(u for u in uniques if u.text == "OK")
    assert ok.keys == ["OK", "OK"]               # same text, translated once


def test_unknown_format_is_reported_and_falls_back(tmp_path):
    path = _w(tmp_path, "notes.txt", "hello")
    assert sf.inspect(path)["status"] == "unsupported"
    with pytest.raises(ValueError, match="unsupported source format"):
        run_ingest([path])


def test_one_mapping_for_every_sheet_with_the_same_layout(tmp_path):
    path = _xlsx(tmp_path, {
        "UI": [["id", "txt"], ["A", "Start"]],
        "Items": [["id", "txt"], ["B", "Sword"]],
        "Notes": [["anything"], ["ignore me"]]})
    rec = sf.read_source(path, mapping={"sheet": "*", "key": "id", "source": "txt"})
    assert sorted(_pairs(rec)) == [("A", "Start"), ("B", "Sword")]
