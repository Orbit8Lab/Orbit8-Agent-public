"""#142: earlier translations as translation memory, read the way source
files are read, each file at a trust level, applied before translation."""
from __future__ import annotations

import io
import json
import zipfile

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient          # noqa: E402

from orbit8 import tm_files                        # noqa: E402
from orbit8.actions import ActionContext, run as run_action  # noqa: E402
from orbit8.graphs.lqa import LQAConfig, in_scope_rows      # noqa: E402
from orbit8.memory import RunDB                    # noqa: E402
from test_references import (GLOSSARY_XLSX, _job, _job_obj,  # noqa: E402
                             _upload, _walk, _xlsx)


@pytest.fixture
def client(tmp_path) -> TestClient:
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    jobs = tmp_path / "jobs"
    return TestClient(create_app(jobs_root=jobs,
                                 runner=JobRunner(jobs, dry_run=True)))

PO = """msgid ""
msgstr ""
"Language: en\\n"

msgctxt "UI_QUIT"
msgid "退出"
msgstr "Quit"

msgid "开始游戏"
msgstr "Start Game"

#, fuzzy
msgid "传说之剑在黑夜中发光。"
msgstr "an old guess"
"""

XLIFF = """<?xml version="1.0" encoding="UTF-8"?>
<xliff version="1.2"><file source-language="zh-CN" target-language="en-US"
 datatype="plaintext" original="game"><body>
<trans-unit id="UI_QUIT"><source>退出</source><target>Quit</target></trans-unit>
<trans-unit id="UI_START"><source>开始游戏</source></trans-unit>
</body></file></xliff>"""


def _rows(job, locale="en"):
    return {r["text"]: r for r in RunDB(job.store.run_db_path(locale))
            .all_segments()}


def _tm(response, file):
    return next(f for f in response.json()["files"] if f["file"] == file)


def _ingested(client):
    jid = _job(client)
    _walk(_job_obj(client, jid), "G1")              # strings are read
    return jid


# ------------------------------------------------------------- reading

def test_a_translated_po_is_read_reported_and_reused(client):
    jid = _ingested(client)
    r = _upload(client, jid, "release-1.0.po", PO.encode())
    assert r.status_code == 200, r.text
    tm = _tm(r, "release-1.0.po")
    assert tm["kind"] == "tm" and tm["reader"] == "po" and tm["status"] == "ok"
    assert tm["counts"] == {"en": 2}
    assert tm["warnings"][0]["message"] == "1 entry is untranslated or fuzzy and not used"
    cov = tm["coverage"]
    assert (cov["strings"], cov["matched"], cov["key"], cov["exact"]) == (4, 2, 1, 1)
    assert tm["recommended"]["level"] == "reuse"
    assert tm["trust"] is None and tm["used_as"] == "reuse"

    job = _job_obj(client, jid)
    _walk(job, "G3")
    rows = _rows(job)
    assert rows["退出"]["target"] == "Quit"
    assert rows["开始游戏"]["target"] == "Start Game"
    assert rows["开始游戏"]["resolution"] == "tm_reuse"
    assert rows["传说之剑在黑夜中发光。"]["resolution"] != "tm_reuse"  # fuzzy
    where = tm_files.provenance(job, "en")
    matches = {rows_uid: p["match"] for rows_uid, p in where.items()}
    assert sorted(matches.values()) == ["exact", "key"]
    assert all(p["file"] == "tm/release-1.0.po" and not p["confirmed"]
               for p in where.values())


def test_xliff_with_targets(client):
    jid = _ingested(client)
    tm = _tm(_upload(client, jid, "old.xlf", XLIFF.encode()), "old.xlf")
    assert (tm["reader"], tm["status"], tm["counts"]) == ("xliff", "ok", {"en": 1})
    assert tm["sample"] == [{"key": "UI_QUIT", "source": "退出", "target": "Quit"}]


def test_a_spreadsheet_keeps_its_key_column(client):
    jid = _ingested(client)
    data = _xlsx([["ID", "中文", "English"], ["UI_QUIT", "退出", "Quit"],
                  ["UI_START", "开始游戏", "Start Game"]])
    tm = _tm(_upload(client, jid, "old.xlsx", data, kind="tm"), "old.xlsx")
    assert tm["status"] == "ok" and tm["reader"] == "table"
    assert tm["sample"][0] == {"key": "UI_QUIT", "source": "退出", "target": "Quit"}
    assert tm["coverage"]["key"] == 2


def test_two_single_language_files_pair_by_key(client):
    jid = _ingested(client)
    old_source = {"UI_QUIT": "退出", "UI_START": "开始",       # changed since
                  "ITEM_SWORD": "传说之剑：攻击力+10"}
    old_target = {"UI_QUIT": "Quit", "UI_START": "Start",
                  "ITEM_SWORD": "Legendary Sword: ATK+10"}
    _upload(client, jid, "strings.zh.json",
            json.dumps(old_source, ensure_ascii=False).encode(), kind="tm")
    r = _upload(client, jid, "strings.en.json",
                json.dumps(old_target).encode(), kind="tm")
    target, source = _tm(r, "strings.en.json"), _tm(r, "strings.zh.json")
    assert (target["status"], target["reader"]) == ("ok", "two files")
    assert target["partner"] == "tm/strings.zh.json"
    assert source["status"] == "source_side" and source["lang"] == "zh"
    cov = target["coverage"]
    # UI_START's source changed since: context, never reused
    assert (cov["matched"], cov["key_changed"]) == (2, 1)


def test_a_zip_of_files_is_unpacked_like_source_files(client):
    jid = _ingested(client)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("tm/release-1.0.po", PO)
        z.writestr("tm/old.xlf", XLIFF)
        z.writestr("__MACOSX/._junk", "x")
    r = _upload(client, jid, "earlier.zip", buf.getvalue(), kind="tm")
    assert r.status_code == 200, r.text
    assert sorted(f["file"] for f in r.json()["files"]) == ["old.xlf",
                                                            "release-1.0.po"]
    folder = _job_obj(client, jid).store.job_dir / "references" / "tm"
    assert sorted(p.name for p in folder.iterdir()) == ["old.xlf",
                                                        "release-1.0.po"]


# ------------------------------------------------------------- levels

@pytest.mark.parametrize("level,status,resolution", [
    ("locked", "accepted", "tm_locked"),
    ("reuse", "accepted", "tm_reuse"),
    ("post_edit", "mtpe", "tm_post_edit"),
    ("reference", None, None),
])
def test_each_trust_level(client, level, status, resolution):
    jid = _ingested(client)
    _upload(client, jid, "release-1.0.po", PO.encode())
    r = client.put(f"/jobs/{jid}/references/tm",
                   json={"file": "release-1.0.po", "trust": level})
    assert r.status_code == 200, r.text
    assert _tm(r, "release-1.0.po")["used_as"] == level
    job = _job_obj(client, jid)
    _walk(job, "G3")
    row = _rows(job)["开始游戏"]
    if status is None:
        # never reused, not even by the translator's own exact-match step
        assert row["resolution"] not in ("tm_reuse", "reuse")
        assert row["target"] != "Start Game"
        return
    assert (row["status"], row["resolution"]) == (status, resolution)
    assert row["target"] == "Start Game"
    lqa = {r["uid"] for r in in_scope_rows(RunDB(job.store.run_db_path("en")),
                                           LQAConfig(game="G", source_lang="zh",
                                                     locale="en"))}
    # LQA does not re-open a locked translation; it checks the others
    assert (row["uid"] in lqa) is (level != "locked")


def test_only_a_lead_locks(tmp_path, monkeypatch):
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.setenv("ORBIT8_BASIC_AUTH", "lead:pw1,ed:pw2")
    monkeypatch.setenv("ORBIT8_PE_LEADS", "lead")
    jobs = tmp_path / "jobs"
    c = TestClient(create_app(jobs_root=jobs,
                              runner=JobRunner(jobs, dry_run=True)))
    body = json.dumps({"UI_QUIT": "退出"}, ensure_ascii=False).encode()
    jid = c.post("/jobs", files={"file": ("s.json", io.BytesIO(body))},
                 data={"game": "G", "source_lang": "zh", "target_locales": "en",
                       "autostart": "false"}, auth=("ed", "pw2")).json()["job_id"]
    _upload(c, jid, "release-1.0.po", PO.encode(), auth=("ed", "pw2"))
    as_ed = {"file": "release-1.0.po", "trust": "locked"}
    assert c.put(f"/jobs/{jid}/references/tm", json=as_ed,
                 auth=("ed", "pw2")).status_code == 403
    assert c.put(f"/jobs/{jid}/references/tm", json={**as_ed, "trust": "post_edit"},
                 auth=("ed", "pw2")).status_code == 200
    assert c.put(f"/jobs/{jid}/references/tm", json=as_ed,
                 auth=("lead", "pw1")).status_code == 200


def test_a_match_that_breaks_the_glossary_is_not_used(client):
    jid = _job(client)
    _upload(client, jid, "terms.xlsx", _xlsx(GLOSSARY_XLSX), kind="glossary")
    job = _job_obj(client, jid)
    _walk(job, "G1")       # the client's terms are in the staged glossary
    bad = PO.replace('msgid "开始游戏"\nmsgstr "Start Game"',
                     'msgid "传说之剑：攻击力+10"\nmsgstr "Sword of Legends: ATK+10"')
    tm = _tm(_upload(client, jid, "vendor.po", bad.encode()), "vendor.po")
    assert tm["coverage"]["clashes"] == 1
    example = tm["coverage"]["clash_examples"][0]
    assert example["terms"] == {"传说之剑": "Legendary Sword"}
    assert tm["recommended"]["level"] == "post_edit"   # 1 of 2 clash
    client.put(f"/jobs/{jid}/references/tm",
               json={"file": "vendor.po", "trust": "locked"})
    _walk(job, "G3")
    row = _rows(job)["传说之剑：攻击力+10"]
    assert row["resolution"] != "tm_locked"           # translated instead
    clash = tm_files.provenance(job, "en")[row["uid"]]
    assert clash["applied"] is False and clash["clash"] == {
        "传说之剑": "Legendary Sword"}


# ----------------------------------------------------------- matching

def test_spacing_case_and_placeholder_names_still_match():
    pairs = [{"key": None, "source": "Deal {0} damage", "target": "造成{0}点伤害",
              "file": "f"},
             {"key": None, "source": "Start  Game", "target": "开始游戏",
              "file": "f"}]
    view = tm_files.View(name="f", file="f", pairs={"zh": pairs})
    index = tm_files.Index([view], {"f": "reuse"}, "zh")
    found = index.find("Deal {amount} damage", [])
    assert (found.match, found.target) == ("normalized", "造成{amount}点伤害")
    assert index.find("start game", []).match == "normalized"
    assert index.find("Deal {a} and {b} damage", []) is None
    assert tm_files.carry_placeholders("{0} of {1}", "{1} of {0}",
                                       "{1}中的{0}") == "{0}中的{1}"


# ----------------------------------------- the AI reads what nothing else can

ARROWS = "\n".join(["退出 => Quit", "开始游戏 => Start Game",
                    "传说之剑：攻击力+10 => Legendary Sword: ATK+10"])

ARROW_SCRIPT = '''
import sys
from orbit8_read import lines, emit
out = []
for n, line in lines(sys.argv[1]):
    if "=>" in line:
        source, target = line.split("=>", 1)
        out.append({"key": f"line{n}", "source": source.strip(),
                    "target": target.strip()})
emit(out)
'''


class Scripted:
    name, model, tokens_spent = "scripted", "s", 0.0

    def __init__(self, *scripts):
        self.scripts = list(scripts)

    def complete(self, system, user, *, temperature=0.0, max_tokens=3000):
        return self.scripts.pop(0)


def test_ai_reads_an_unknown_layout_a_person_confirms_and_the_client_keeps_it(client):
    jid = _ingested(client)
    tm = _tm(_upload(client, jid, "notes.csv", ARROWS.encode(), kind="tm"),
             "notes.csv")
    assert tm["status"] in ("needs_mapping", "needs_script")
    job = _job_obj(client, jid)
    ctx = ActionContext(by="ed", factory=lambda _locale: Scripted(ARROW_SCRIPT))
    out = run_action("read_reference_file", job, {"file": "notes.csv"}, ctx)
    assert out["status"] == "done" and out["result"]["count"] == 3
    tm = _tm(client.get(f"/jobs/{jid}/references"), "notes.csv")
    assert tm["status"] == "script_pending" and tm["used_as"] is None
    assert tm["script"]["sample"][0] == {"key": "line1", "source": "退出",
                                         "target": "Quit"}

    r = client.put(f"/jobs/{jid}/references/tm/script/confirm",
                   params={"file": "notes.csv"})
    tm = _tm(r, "notes.csv")
    assert tm["status"] == "ok" and tm["coverage"]["matched"] == 3

    # the client's next job reads the same layout without a model call
    other = _ingested(client)
    # (same layout and name: a CSV's one sheet is named after the file)
    r = _upload(client, other, "notes.csv", ARROWS.encode(), kind="tm")
    tm = _tm(r, "notes.csv")
    assert tm["status"] == "ok" and tm["script"]["origin"] == "library"
    assert r.json()["applied"]["tm_read_by_saved_script"] == ["notes.csv"]


def test_saved_for_the_client_with_its_level(client):
    jid = _ingested(client)
    _upload(client, jid, "release-1.0.po", PO.encode())
    client.put(f"/jobs/{jid}/references/tm",
               json={"file": "release-1.0.po", "trust": "locked"})
    client.post(f"/jobs/{jid}/references/save",
                params={"file": "tm/release-1.0.po"})
    other = _job(client)
    r = client.post(f"/jobs/{other}/references/library",
                    json={"name": "tm/release-1.0.po"})
    assert r.json()["library"] == [{"name": "tm/release-1.0.po", "kind": "tm",
                                    "file": "release-1.0.po",
                                    "size": len(PO.encode())}]
    assert _tm(r, "release-1.0.po")["trust"] == "locked"


def test_the_chat_knows_each_tm_file_and_its_recommendation(client):
    from orbit8.orchestrator import ChatOrchestrator
    jid = _ingested(client)
    _upload(client, jid, "release-1.0.po", PO.encode())
    chat = ChatOrchestrator(_job_obj(client, jid), None, operator="ed",
                            dry_run=True)
    [line] = chat._tm_facts()
    assert line.startswith("[job facts] TM file release-1.0.po: ok, 2 pairs")
    assert "matches 2/4 strings" in line and "recommended reuse" in line
    assert "not confirmed by a person (set_tm_file)" in line


def test_a_changed_source_under_the_same_key_is_the_starting_point(client):
    """#167: the client file holds UI_QUIT with an older source. It is not
    reused, but the translator revises its old translation."""
    jid = _ingested(client)
    older = PO.replace('msgid "退出"\nmsgstr "Quit"',
                       'msgid "退出游戏"\nmsgstr "Quit Game"')
    tm = _tm(_upload(client, jid, "old.po", older.encode()), "old.po")
    assert tm["coverage"]["key_changed"] == 1
    job = _job_obj(client, jid)
    _walk(job, "G3")
    row = _rows(job)["退出"]
    assert row["resolution"] != "tm_reuse"
    db = RunDB(job.store.run_db_path("en"))
    assert db.previous(row["uid"]) == {"target": "Quit Game",
                                       "resolution": "client-file",
                                       "text": "退出游戏"}
    assert tm_files.provenance(job, "en")[row["uid"]]["match"] == "key_changed"
