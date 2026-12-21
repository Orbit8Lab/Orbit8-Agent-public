"""#59: reference files (glossary, TM, style guide) uploaded with a job.

Done when:
- an uploaded glossary appears as the T1 glossary at G1;
- an uploaded TMX produces TM hits during translation;
- a style-guide file is stored and listed;
- unsafe names, wrong types and oversize files are refused.
"""
from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient          # noqa: E402

from orbit8 import references as rf                # noqa: E402
from orbit8.controller import Job                  # noqa: E402
from orbit8.memory import RunDB                    # noqa: E402

SOURCE = {
    "UI_START": "开始游戏",
    "UI_QUIT": "退出",
    "ITEM_SWORD": "传说之剑：攻击力+10",
    "DLG_1": "传说之剑在黑夜中发光。",
}

TMX = """<?xml version="1.0" encoding="UTF-8"?>
<tmx version="1.4"><header srclang="zh-CN" segtype="sentence"/><body>
<tu><tuv xml:lang="zh-CN"><seg>退出</seg></tuv>
    <tuv xml:lang="en-US"><seg>Quit</seg></tuv></tu>
<tu><tuv xml:lang="zh-CN"><seg>开始游戏</seg></tuv>
    <tuv xml:lang="ja"><seg>ゲーム開始</seg></tuv></tu>
</body></tmx>"""

TBX = """<?xml version="1.0"?>
<tbx type="TBX-Basic" xml:lang="en"><text><body>
<termEntry id="t1"><descrip type="definition">the hero's blade</descrip>
  <langSet xml:lang="zh-CN"><tig><term>传说之剑</term></tig></langSet>
  <langSet xml:lang="en"><tig><term>Legendary Sword</term></tig></langSet>
</termEntry>
<termEntry id="t2">
  <langSet xml:lang="zh-TW"><tig><term>退出</term></tig></langSet>
  <langSet xml:lang="en"><tig><term>Exit</term></tig></langSet>
</termEntry>
</body></text></tbx>"""


def _xlsx(rows) -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    for row in rows:
        wb.active.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


GLOSSARY_XLSX = [["中文", "English", "备注"],
                 ["传说之剑", "Legendary Sword", "weapon name"]]


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    jobs = tmp_path / "jobs"
    return TestClient(create_app(jobs_root=jobs,
                                 runner=JobRunner(jobs, dry_run=True)))


def _job(client: TestClient, **extra) -> str:
    body = json.dumps(SOURCE, ensure_ascii=False).encode("utf-8")
    r = client.post("/jobs", files={"file": ("strings.json", io.BytesIO(body))},
                    data={"game": "G", "source_lang": "zh",
                          "target_locales": "en", "autostart": "false",
                          **extra})
    assert r.status_code == 201, r.text
    return r.json()["job_id"]


def _upload(client, jid, name, data, kind=None, **auth):
    return client.post(f"/jobs/{jid}/references",
                       files=[("files", (name, io.BytesIO(data)))],
                       data={"kind": kind} if kind else {}, **auth)


def _job_obj(client, jid) -> Job:
    return Job(client.app.state.jobs_root, jid)


def _walk(job: Job, until: str, *, max_steps: int = 200) -> None:
    order = [("G0", "a"), ("SA", "r"), ("G1", "b"), ("G2", "c"), ("G3", None)]
    for gate, by in order:
        if job.approved(gate) or (gate == "SA"
                                  and not job.source_review_enabled()):
            continue
        for _ in range(max_steps):
            if job.derive().gate == gate:
                break
            job.next_step(dry_run=True)
        else:
            raise AssertionError(f"never reached {gate}: {job.derive()}")
        if gate == until:
            return
        job.approve(gate, by=by)


def _staged(job: Job, locale="en") -> dict:
    path = job.store.stage_dir(3) / f"t1.{locale}.staged.json"
    return json.loads(path.read_text(encoding="utf-8"))["terms"]


# ---------------------------------------------------------------- glossary

def test_uploaded_glossary_is_locked_t1_at_g1(client):
    jid = _job(client)
    r = _upload(client, jid, "terms.xlsx", _xlsx(GLOSSARY_XLSX), "glossary")
    assert r.status_code == 200, r.text
    [entry] = r.json()["files"]
    assert entry["status"] == "ok" and entry["counts"] == {"en": 1}
    assert entry["pairs"] == ["zh→en"]
    assert entry["sample"][0] == {"source": "传说之剑",
                                  "target": "Legendary Sword",
                                  "note": "weapon name"}

    job = _job_obj(client, jid)
    _walk(job, "G1")
    term = _staged(job)["传说之剑"]
    assert term["translation"] == "Legendary Sword" and term["locked"]
    assert term["source"] == "client glossary terms.xlsx"
    assert term["sense_note"] == "weapon name"
    job.approve("G1", by="b")
    assert job._glossary("en").locked_map(locked_only=True)["传说之剑"] == \
        "Legendary Sword"
    # frozen now: a glossary file can no longer be added
    r = _upload(client, jid, "more.tbx", TBX.encode())
    assert r.status_code == 409


def test_glossary_uploaded_after_staging_updates_it_now(client):
    jid = _job(client)
    job = _job_obj(client, jid)
    _walk(job, "G1")
    assert "传说之剑" not in _staged(job) or \
        _staged(job)["传说之剑"].get("source") is None
    r = _upload(client, jid, "terms.tbx", TBX.encode())
    assert r.status_code == 200, r.text
    assert r.json()["applied"]["glossary"] == {"en": 1}
    assert _staged(job)["传说之剑"]["translation"] == "Legendary Sword"
    # zh-TW is not the job's zh source: that entry is not used
    assert "退出" not in {k for k, v in _staged(job).items()
                          if v.get("source", "").startswith("client")}


def test_a_person_edit_at_g1_is_not_overridden(client):
    jid = _job(client)
    _upload(client, jid, "terms.xlsx", _xlsx(GLOSSARY_XLSX), "glossary")
    job = _job_obj(client, jid)
    _walk(job, "G1")
    path = job.store.stage_dir(3) / "t1.en.staged.json"
    terms = _staged(job)
    terms["传说之剑"] = {**terms["传说之剑"], "translation": "Sword of Legend"}
    path.write_text(json.dumps({"terms": terms}, ensure_ascii=False))
    job.approve("G1", by="b")                   # freeze re-checks references
    assert job._glossary("en").locked_map()["传说之剑"] == "Sword of Legend"


def test_unsure_columns_wait_for_a_mapping(client):
    jid = _job(client)
    # three text columns, none named for a language or a role
    csv = "term,render,alt\n传说之剑,Legendary Sword,Sword\n".encode("utf-8")
    [entry] = _upload(client, jid, "g.csv", csv, "glossary").json()["files"]
    assert entry["status"] == "needs_mapping"
    assert entry["headers"] == ["term", "render", "alt"]
    r = client.put(f"/jobs/{jid}/references/mapping", json={
        "file": "glossary/g.csv",
        "mapping": {"header_row": 1, "source": "term",
                    "targets": {"en": "render"}}})
    [entry] = r.json()["files"]
    assert entry["status"] == "ok" and entry["counts"] == {"en": 1}


def test_removing_a_glossary_takes_its_terms_out(client):
    jid = _job(client)
    job = _job_obj(client, jid)
    _walk(job, "G1")
    _upload(client, jid, "terms.tbx", TBX.encode())
    assert "传说之剑" in _staged(job)
    r = client.delete(f"/jobs/{jid}/references",
                      params={"file": "glossary/terms.tbx"})
    assert r.status_code == 200 and r.json()["files"] == []
    assert _staged(job).get("传说之剑", {}).get("source") != \
        "client glossary terms.tbx"


# ---------------------------------------------------------------------- TM

def test_uploaded_tmx_gives_tm_hits_during_translation(client):
    jid = _job(client)
    r = _upload(client, jid, "memory.tmx", TMX.encode())
    assert r.status_code == 200, r.text
    [entry] = r.json()["files"]
    assert entry["kind"] == "tm" and entry["counts"] == {"en": 1}
    assert r.json()["applied"] == {"tm_pairs": 1}

    job = _job_obj(client, jid)
    conn = sqlite3.connect(job.store.tm_path())
    assert conn.execute("SELECT source, target, locale, origin FROM tm"
                        ).fetchall() == [("退出", "Quit", "en", "client")]
    _walk(job, "G3")
    row = next(s for s in RunDB(job.store.run_db_path("en")).all_segments()
               if s["text"] == "退出")
    assert row["target"] == "Quit"
    # #142: applied before translation, at the file's (recommended) level
    assert row["resolution"] == "tm_reuse"


def test_removing_a_tm_removes_its_pairs(client):
    jid = _job(client)
    _upload(client, jid, "memory.tmx", TMX.encode())
    client.delete(f"/jobs/{jid}/references", params={"file": "tm/memory.tmx"})
    conn = sqlite3.connect(_job_obj(client, jid).store.tm_path())
    assert conn.execute("SELECT COUNT(*) FROM tm").fetchone() == (0,)


def test_client_tm_ranks_between_human_and_machine(tmp_path):
    from orbit8.memory import TranslationMemory
    tm = TranslationMemory(tmp_path / "tm.db")
    tm.store("退出", "Leave", "en", origin="machine")
    tm.store("退出", "Quit", "en", origin="client")
    assert tm.lookup("退出", "en") == "Quit"
    tm.store("退出", "Exit", "en", origin="human")
    assert tm.lookup("退出", "en") == "Exit"
    assert tm.rendering_map("en")["退出"] == "Exit"


# ------------------------------------------------------------ style guides

def test_style_guide_is_stored_listed_and_downloadable(client):
    jid = _job(client)
    r = _upload(client, jid, "Style Guide.md", "# Tone\nCasual.".encode())
    [entry] = r.json()["files"]
    assert entry["kind"] == "style" and entry["status"] == "stored"
    assert entry["format"] == "md"
    r = client.get(f"/jobs/{jid}/references/download",
                   params={"file": entry["name"]})
    assert r.status_code == 200 and r.content == "# Tone\nCasual.".encode()


# ----------------------------------------------------------------- refusals

def test_unsafe_name_stays_inside_the_job(client):
    jid = _job(client)
    r = _upload(client, jid, "../../escape.tmx", TMX.encode())
    assert r.status_code == 200, r.text
    [entry] = r.json()["files"]
    job = _job_obj(client, jid)
    path = job.references().path_of(entry)
    assert path.resolve().is_relative_to(
        (job.store.job_dir / "references" / "tm").resolve())
    assert ".." not in entry["file"]


def test_wrong_type_missing_kind_and_oversize_are_refused(client, monkeypatch):
    jid = _job(client)
    assert _upload(client, jid, "x.exe", b"MZ", "glossary").status_code == 400
    assert _upload(client, jid, "terms.xlsx",
                   _xlsx(GLOSSARY_XLSX)).status_code == 400   # which kind?
    assert _upload(client, jid, "a.md", b"x", "banana").status_code == 400
    monkeypatch.setattr(rf, "MAX_BYTES", 10)
    r = _upload(client, jid, "big.md", b"x" * 100)
    assert r.status_code == 413
    folder = _job_obj(client, jid).store.job_dir / "references" / "style"
    assert not any(folder.glob("big*"))
    assert client.get(f"/jobs/{jid}/references").json()["files"] == []


# ------------------------------------------------- leads and client library

USERS = {"lead": "pw-lead", "ed": "pw-ed"}


@pytest.fixture
def team(tmp_path, monkeypatch):
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.setenv("ORBIT8_BASIC_AUTH",
                       ",".join(f"{u}:{p}" for u, p in USERS.items()))
    monkeypatch.setenv("ORBIT8_PE_LEADS", "lead")
    jobs = tmp_path / "jobs"
    client = TestClient(create_app(jobs_root=jobs,
                                   runner=JobRunner(jobs, dry_run=True)))
    return client, (lambda u: {"auth": (u, USERS[u])})


def _team_job(client, auth) -> str:
    body = json.dumps(SOURCE, ensure_ascii=False).encode("utf-8")
    r = client.post("/jobs", files={"file": ("s.json", io.BytesIO(body))},
                    data={"game": "G", "source_lang": "zh",
                          "target_locales": "en", "autostart": "false"},
                    **auth)
    return r.json()["job_id"]


def test_remove_and_save_for_client_are_lead_actions(team):
    client, as_ = team
    jid = _team_job(client, as_("lead"))
    r = _upload(client, jid, "memory.tmx", TMX.encode(), **as_("ed"))
    assert r.status_code == 200
    assert r.json()["files"][0]["added_by"] == "ed"
    assert client.delete(f"/jobs/{jid}/references",
                         params={"file": "tm/memory.tmx"},
                         **as_("ed")).status_code == 403
    assert client.post(f"/jobs/{jid}/references/save",
                       params={"file": "tm/memory.tmx"},
                       **as_("ed")).status_code == 403
    r = client.post(f"/jobs/{jid}/references/save",
                    params={"file": "tm/memory.tmx"}, **as_("lead"))
    assert r.status_code == 200
    assert r.json()["files"][0]["saved_to_client"] is True
    assert r.json()["library"] == [{"name": "tm/memory.tmx", "kind": "tm",
                                    "file": "memory.tmx",
                                    "size": len(TMX.encode())}]

    # a second job of the same client adds it in one click, mapping and all
    other = _team_job(client, as_("lead"))
    r = client.post(f"/jobs/{other}/references/library",
                    json={"name": "tm/memory.tmx"}, **as_("ed"))
    assert r.status_code == 200, r.text
    [entry] = r.json()["files"]
    assert entry["from_library"] == "tm/memory.tmx"
    assert r.json()["applied"] == {"tm_pairs": 1}
    assert client.post(f"/jobs/{other}/references/library",
                       json={"name": "tm/../../x"},
                       **as_("ed")).status_code == 404


def test_saved_mapping_travels_with_the_file(client):
    jid = _job(client)
    csv = "term,render\n传说之剑,Legendary Sword\n".encode("utf-8")
    _upload(client, jid, "g.csv", csv, "glossary")
    client.put(f"/jobs/{jid}/references/mapping", json={
        "file": "glossary/g.csv",
        "mapping": {"header_row": 1, "source": "term",
                    "targets": {"en": "render"}}})
    client.post(f"/jobs/{jid}/references/save",
                params={"file": "glossary/g.csv"})
    other = _job(client)
    r = client.post(f"/jobs/{other}/references/library",
                    json={"name": "glossary/g.csv"})
    assert r.json()["files"][0]["status"] == "ok"


# ------------------------------------------------------------------ readers

def test_tbx_and_tmx_readers(tmp_path):
    tbx = tmp_path / "t.tbx"
    tbx.write_text(TBX, encoding="utf-8")
    out = rf.read_tbx(tbx, source_lang="zh-CN", locales=["en"])
    assert out == {"en": [{"source": "传说之剑", "target": "Legendary Sword",
                           "note": "the hero's blade"}]}
    tmx = tmp_path / "m.tmx"
    tmx.write_text(TMX, encoding="utf-8")
    out = rf.read_tmx_pairs(tmx, source_lang="zh", locales=["en", "ja"])
    assert out == {"en": [{"source": "退出", "target": "Quit"}],
                   "ja": [{"source": "开始游戏", "target": "ゲーム開始"}]}


def test_proposal_finds_language_columns():
    rows = [["ID", "简体中文", "English", "日本語", "Type"],
            ["1", "传说之剑", "Legendary Sword", "伝説の剣", "item"]]
    mapping, confidence, reasons = rf.propose_table(
        rows, sheet="S", source_lang="zh", locales=["en", "ja", "ko"])
    assert mapping.source == "简体中文"
    assert mapping.targets == {"en": "English", "ja": "日本語"}
    assert mapping.type == "Type"
    assert confidence == "low" and reasons == ["no column named for ko"]


# ------------------------------------------------- starter style guides

def test_starter_style_guides_ship_and_match_the_enforced_rules():
    """The downloadable guides are rendered from style_defaults, the rules
    the pipeline checks; regenerate with
    `render_starter_style_guides(builtin_dir())` after changing them."""
    from orbit8.template_library import (builtin_dir, load_manifest,
                                         render_starter_style_guides)
    for rel, text in render_starter_style_guides().items():
        assert (builtin_dir() / rel).read_text(encoding="utf-8") == text, rel
    pairs = {t.pair for t in load_manifest() if t.kind == "style-guide"}
    assert pairs == {("zh-CN", "en"), ("en", "zh-CN")}


@pytest.mark.parametrize("source,target,expected", [
    ("zh", "en", "style-guide-zh-en"), ("zh-CN", "en-US", "style-guide-zh-en"),
    ("en", "zh-CN", "style-guide-en-zh"), ("en", "zh", "style-guide-en-zh"),
    ("en", "zh-TW", None), ("zh-Hant", "en", None), ("ja", "en", None)])
def test_starter_style_guide_for_a_pair(source, target, expected):
    from orbit8.template_library import starter_style_guide
    found = starter_style_guide(source, target)
    assert (found.id if found else None) == expected


def test_references_list_the_starter_guide_and_it_downloads(client):
    jid = _job(client, target_locales="en,ja,zh-TW")   # zh → en, ja, zh-TW
    starters = client.get(f"/jobs/{jid}/references").json()[
        "starter_style_guides"]
    assert [(s["locale"], s["template_id"]) for s in starters] == [
        ("en", "style-guide-zh-en")]
    assert starters[0]["rules"] >= 10
    d = client.get("/templates/style-guide-zh-en/download")
    assert d.status_code == 200 and d.text.startswith("# Style guide")


def test_a_rewind_to_the_glossary_step_keeps_the_client_terms(client):
    """A rewind archives the staged glossary but not the reference's
    "applied" mark: the glossary step built again must still merge the
    client's file, or its locked terms silently vanish."""
    from orbit8 import step_rewind as sr
    from orbit8 import timeline as tl
    jid = _job(client)
    _upload(client, jid, "terms.xlsx", _xlsx(GLOSSARY_XLSX), "glossary")
    job = _job_obj(client, jid)
    _walk(job, "G1")
    assert _staged(job)["传说之剑"]["source"] == "client glossary terms.xlsx"
    def before_glossary(s):
        start = job.store.job_dir / "steps" / f"{s['n']:04d}" / "start.json"
        return "s3/t1.en.staged.json" not in json.loads(
            start.read_text())["files"]

    step = max((s for s in tl.steps(job) if before_glossary(s)),
               key=lambda s: s["n"])        # the step that staged it
    sr.rewind(job, step["n"], by="lead", reason="new analysis")
    assert not (job.store.stage_dir(3) / "t1.en.staged.json").exists()
    _walk(job, "G1")
    term = _staged(job)["传说之剑"]
    assert term["source"] == "client glossary terms.xlsx" and term["locked"]
    assert term["translation"] == "Legendary Sword"
