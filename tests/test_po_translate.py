"""Incremental translation of a received drop's untranslated strings."""
import json
from pathlib import Path

import openpyxl

from orbit8.po_translate import translate_untranslated
from orbit8.standards import MTPE_FORM_HEADERS

PO = '''﻿msgid ""
msgstr ""
"Project-Id-Version: test\\n"
"Content-Type: text/plain; charset=utf-8\\n"
"Language: en\\n"

msgctxt ",K1"
msgid "霜语祭司"
msgstr "Frostwhisper Priest"

msgctxt ",K2"
msgid "裂隙点"
msgstr ""

msgctxt ",K3"
msgid "摧毁所有裂隙点获得胜利"
msgstr ""

msgctxt ",K4"
msgid "一把破旧的弯刀"
msgstr ""
'''

T1 = {"metadata": {"game": "测试", "locale": "en",
                   "family_rules": {"灼烧": {"translation":
                                             "Burning"}}},
      "terms": {"裂隙点": {"translation": "Rift Node", "locked": True},
                "弯刀": {"translation": "Scimitar", "locked": True},
                # unlocked mined entry — steers the prompt but must NOT
                # be gate-enforced (K3 says Destroy, not Demolish)
                "摧毁": {"translation": "Demolish", "locked": False}}}


class FakeProvider:
    """First pass violates the 弯刀 ruling; repair pass fixes it.
    Keys arrive as opaque aliases (s0, s1, …) — the fake answers by
    SOURCE CONTENT, like a real model."""
    name, model = "fake", "t"

    def __init__(self):
        self.tokens_spent = 0.0

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        import re
        blocks = re.findall(r"^### (\S+)\n(.*?)(?=\n### |\Z)", user,
                            flags=re.M | re.S)
        items = []
        for key, text in blocks:
            if key == "END":
                continue
            if "摧毁所有裂隙点" in text:
                target = "Destroy all Rift Nodes to win"
            elif "破旧的弯刀" in text:
                target = ("A worn-out Scimitar" if temperature == 0.0
                          else "A worn-out greatsword")
            else:
                target = f"[en]{text.strip()}"
            items.append({"key": key, "target_text": target})
        return json.dumps({"items": items})


def _setup(tmp_path: Path):
    po = tmp_path / "Game.po"
    po.write_text(PO, encoding="utf-8", newline="")
    t1 = tmp_path / "glossary_terms.json"
    t1.write_text(json.dumps(T1, ensure_ascii=False), encoding="utf-8")
    return po, t1


def test_translate_flow(tmp_path: Path):
    po, t1 = _setup(tmp_path)
    out = tmp_path / "out"
    run = translate_untranslated(po, t1, out, provider=FakeProvider(),
                                 game="测试")
    # K2 is an exact glossary hit → prefilled, zero LLM
    assert run.prefilled == {",K2": "Rift Node"}
    assert run.translated[",K3"] == "Destroy all Rift Nodes to win"
    # K4 violated 弯刀=Scimitar on pass 1, repaired on retry
    assert run.translated[",K4"] == "A worn-out Scimitar"
    assert run.repaired == [",K4"]
    assert run.violations == []
    assert run.sanity == "ok"


def test_patched_po_fidelity(tmp_path: Path):
    po, t1 = _setup(tmp_path)
    out = tmp_path / "out"
    translate_untranslated(po, t1, out, provider=FakeProvider(),
                           game="测试")
    original = po.read_text(encoding="utf-8")
    patched = (out / "Game.po").read_text(encoding="utf-8")
    # untouched entry byte-identical, BOM preserved, only empties filled
    assert 'msgstr "Frostwhisper Priest"' in patched
    assert patched.startswith("﻿")
    assert 'msgstr "Rift Node"' in patched
    for line in original.splitlines():
        if "msgstr" not in line:
            assert line in patched                # non-msgstr lines intact


def test_reuse_from_previous_run(tmp_path: Path):
    po, t1 = _setup(tmp_path)
    prev = tmp_path / "prev.po"
    prev.write_text('''﻿msgid ""
msgstr ""
"Content-Type: text/plain; charset=utf-8\\n"

msgctxt ",K3"
msgid "摧毁所有裂隙点获得胜利"
msgstr "Destroy every Rift Node to claim victory"

msgctxt ",OTHERKEY"
msgid "一把破旧的弯刀"
msgstr "A battered Scimitar"

msgctxt ",K2"
msgid "缺口点"
msgstr "Old stale rendering"
''', encoding="utf-8", newline="")
    out = tmp_path / "out"
    run = translate_untranslated(po, t1, out, provider=FakeProvider(),
                                 game="测试", reuse_from=prev)
    # K3 carried by exact key; K4 carried by identical source text
    # (different key in prev run) — neither costs an LLM call.
    # K2's key exists in prev BUT with a DIFFERENT source (缺口点 vs
    # 裂隙点) → stale, must NOT be carried (glossary prefill wins).
    assert run.reused == {
        ",K3": "Destroy every Rift Node to claim victory",
        ",K4": "A battered Scimitar"}
    assert run.translated == {} and run.violations == []
    assert run.prefilled == {",K2": "Rift Node"}
    report = json.loads((out / "translate_report.json").read_text())
    assert report["reused"] == 2


def test_mtpe_form_and_report(tmp_path: Path):
    po, t1 = _setup(tmp_path)
    out = tmp_path / "out"
    translate_untranslated(po, t1, out, provider=FakeProvider(),
                           game="测试")
    book = openpyxl.load_workbook(out / "mtpe_form.xlsx")
    sheet = book["MTPE"]
    rows = list(sheet.iter_rows(values_only=True))
    assert list(rows[0]) == list(MTPE_FORM_HEADERS)
    assert len(rows) - 1 == 3                     # K2 K3 K4
    decision_col = list(MTPE_FORM_HEADERS).index("PE_Decision")
    assert all(not r[decision_col] for r in rows[1:])   # PE cols empty
    report = json.loads((out / "translate_report.json").read_text())
    assert report["prefilled"] == 1 and report["translated"] == 2
    assert "NOT A DELIVERABLE" in (out / "translate_report.md").read_text()
