"""Plain gettext .po files, with no msgctxt (#106).

Every reader used to assume Unreal exports, where each entry starts with
a unique msgctxt: a gettext file read as one string (the last) and the
writer patched nothing. The file below is synthetic, in the shape a
Transifex/Weblate export has: header, `#:` references, wrapped strings,
an escaped quote, a fuzzy entry, a plural and an obsolete entry.
"""
import json
import re
from pathlib import Path

from orbit8 import source_formats as sf
from orbit8.exports import read_po_entries
from orbit8.ingest import ingest_po
from orbit8.po_file import hashed_key, raw_count, read_po
from orbit8.po_patch import patch_po_file, read_raw_entries
from orbit8.po_sanity import check_format
from orbit8.po_translate import translate_untranslated

GETTEXT = '''# Example Game translation
# Copyright (C) 2026 Example Team
msgid ""
msgstr ""
"Project-Id-Version: Example\\n"
"Content-Type: text/plain; charset=UTF-8\\n"
"Content-Transfer-Encoding: 8bit\\n"
"Language: fr\\n"
"Plural-Forms: nplurals=__N__; plural=(n > 1);\\n"

#: ../data/world/critters/badger/init.lua:7
msgid "Badger"
msgstr "Blaireau"

#: ../data/world/critters/bunny/init.lua:7
msgid "Bunny"
msgstr ""

#: ../data/ui/help.lua:12
msgid ""
"Build roads between flags to move wares. A long line wraps onto "
"the next line in the file."
msgstr ""

#: ../data/ui/help.lua:20
msgid "Press \\"OK\\" to continue"
msgstr ""

#: ../data/ui/menu.lua:3
#, fuzzy
msgid "Quit"
msgstr "Quitter"

#: ../data/ui/stock.lua:9
msgid "%d ware"
msgid_plural "%d wares"
msgstr[0] ""
"%d marchandise"
msgstr[1] "%d marchandises"

#~ msgid "Old string"
#~ msgstr "Ancienne"
'''

UNREAL = '''﻿msgid ""
msgstr ""
"Content-Type: text/plain; charset=UTF-8\\n"

#. Key:\tK1
#: /Game/UI/Main.Main_C:Title
msgctxt ",K1"
msgid "开始"
msgstr "Start"

msgctxt ",K2"
msgid "退出"
msgstr ""
'''


def _write(tmp_path: Path, text: str, name: str = "fr.po", plurals: int = 2) -> Path:
    path = tmp_path / name
    text = text.replace("__N__", str(plurals))
    if plurals == 1:                    # one form: only msgstr[0]
        text = text.replace('msgstr[1] "%d marchandises"\n', "")
    path.write_text(text, encoding="utf-8", newline="")
    return path


def test_every_gettext_entry_is_read(tmp_path):
    path = _write(tmp_path, GETTEXT)
    records = ingest_po(path)
    assert [r.text for r in records] == [
        "Badger", "Bunny",
        "Build roads between flags to move wares. A long line wraps onto "
        "the next line in the file.",
        'Press "OK" to continue', "Quit", "%d ware"]
    assert records[0].context == "../data/world/critters/badger/init.lua:7"
    assert len({r.key for r in records}) == 6          # unique keys
    assert raw_count(path.read_text(encoding="utf-8")) == 6


def test_translations_and_flags(tmp_path):
    path = _write(tmp_path, GETTEXT)
    targets = {source: target for _k, source, target, _loc in read_po_entries(path)}
    assert targets["Badger"] == "Blaireau"
    assert targets["Bunny"] == ""
    # a plural's continuation lines belong to its msgstr[0], not the msgid
    assert targets["%d ware"] == "%d marchandise"
    entries = {e.msgid: e for e in read_po(path)}
    assert entries["Quit"].fuzzy
    assert entries["%d ware"].plural and entries["%d ware"].msgstr[1] == "%d marchandises"
    assert "Old string" not in entries                  # obsolete
    raw = {source: target for _k, source, target in read_raw_entries(path)}
    assert raw['Press \\"OK\\" to continue'] == ""


def test_keys_follow_the_text_not_the_position(tmp_path):
    first = {s: k for k, s, _t, _l in read_po_entries(_write(tmp_path, GETTEXT))}
    blocks = GETTEXT.split("\n\n")
    reordered = "\n\n".join([blocks[0], blocks[2], blocks[1]] + blocks[3:])
    again = {s: k for k, s, _t, _l in read_po_entries(
        _write(tmp_path, reordered, name="again.po"))}
    assert first == again
    assert first["Badger"] == hashed_key(None, "Badger")


def test_unreal_keys_are_unchanged(tmp_path):
    path = _write(tmp_path, UNREAL, name="zh.po")
    assert [(k, s, t) for k, s, t, _l in read_po_entries(path)] == [
        (",K1", "开始", "Start"), (",K2", "退出", "")]
    assert read_po_entries(path)[0][3] == "/Game/UI/Main.Main_C:Title"


def test_a_shared_context_is_a_category_not_a_name(tmp_path):
    text = ('msgctxt "menu"\nmsgid "Open"\nmsgstr ""\n\n'
            'msgctxt "menu"\nmsgid "Close"\nmsgstr ""\n\n'
            'msgctxt "button"\nmsgid "Open"\nmsgstr ""\n')
    keys = [k for k, *_ in read_po_entries(_write(tmp_path, text))]
    assert len(set(keys)) == 3
    assert keys[2] == "button"                          # unique: its own name


def test_patch_writes_every_entry_back(tmp_path):
    src = _write(tmp_path, GETTEXT, plurals=1)
    entries = read_po_entries(src)
    wanted = {k: f"<{s}>" for k, s, _t, _l in entries}
    dst = tmp_path / "out.po"
    applied = patch_po_file(src, dst, wanted)
    assert sorted(applied) == sorted(wanted)            # plural too: one form
    back = {s: t for _k, s, t, _l in read_po_entries(dst)}
    assert back == {s: f"<{s}>" for s in back}
    patched = dst.read_text(encoding="utf-8")
    assert 'msgstr "<Press \\"OK\\" to continue>"' in patched
    assert "#~ msgid \"Old string\"" in patched         # untouched lines kept
    assert patched.count("\n") < src.read_text(encoding="utf-8").count("\n")


def test_patch_leaves_multi_form_plurals_to_a_person(tmp_path):
    src = _write(tmp_path, GETTEXT, plurals=2)
    plural_key = next(k for k, s, *_ in read_po_entries(src) if s == "%d ware")
    applied = patch_po_file(src, tmp_path / "out.po", {plural_key: "x"})
    assert applied == []


def test_sanity_does_not_apply_unreal_rules_to_gettext(tmp_path):
    path = _write(tmp_path, GETTEXT)
    errors = [str(i) for i in check_format(path, expect_bom=False)
              if i.severity == "ERROR"]
    assert errors == []
    unreal = _write(tmp_path, UNREAL.replace('msgctxt ",K2"\n', ""), name="zh.po")
    assert any("no msgctxt" in str(i) for i in check_format(unreal))


def test_sources_page_reads_all_and_flags_a_short_reading(tmp_path, monkeypatch):
    path = _write(tmp_path, GETTEXT)
    report = sf.inspect(path)
    assert (report["count"], report["expected"], report["warning"]) == (6, 6, None)
    # a reader that returns too little is noticed, not trusted
    monkeypatch.setattr(sf, "read_source",
                        lambda *a, **k: ingest_po(path)[-1:])
    short = sf.inspect(path)
    assert short["count"] == 1
    assert short["warning"].startswith("read 1 of the 6 entries")


class EchoProvider:
    name, model = "fake", "t"
    tokens_spent = 0.0

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        blocks = re.findall(r"^### (\S+)\n(.*?)(?=\n### |\Z)", user, flags=re.M | re.S)
        return json.dumps({"items": [{"key": k, "target_text": f"FR {t.strip()}"}
                                     for k, t in blocks if k != "END"]})


def test_translate_and_deliver_a_gettext_file(tmp_path):
    src = _write(tmp_path, GETTEXT, plurals=1)
    t1 = tmp_path / "terms.json"
    t1.write_text(json.dumps({"metadata": {"game": "g", "locale": "fr"}, "terms": {}}),
                  encoding="utf-8")
    run = translate_untranslated(src, t1, tmp_path / "out", provider=EchoProvider(),
                                 game="g", locale="fr", source_lang="en")
    assert run.total == 6 and run.todo == 3             # Bunny, wrapped, quoted
    back = {s: t for _k, s, t, _l in read_po_entries(tmp_path / "out" / "fr.po")}
    assert back["Bunny"] == "FR Bunny"
    assert back['Press "OK" to continue'] == 'FR Press "OK" to continue'
    assert back["Badger"] == "Blaireau"                 # translated already
    assert run.sanity == "ok"
