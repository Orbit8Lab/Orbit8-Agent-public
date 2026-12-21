"""Stage 6 files: PE forms, jsonl and .po — export, vendor round trip and
standalone sessions (D19)."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from orbit8.memory import RunDB
from orbit8.pe import files as pe_files
from orbit8.schemas import UniqueString

ROWS = [  # uid, source, target, keys
    ("u0000", "Start Game", "开始游戏", ["UI_START", "UI_TITLE_START"]),
    ("u0001", "Press {Text} to jump!", "按{Text}跳！", ["UI_JUMP"]),
    ("u0002", "Line one\nLine two", "第一行\n第二行", ["DLG_TWO_LINES"]),
    ("u0003", "  spaced  ", "  有空格  ", ["UI_SPACED"]),
]


def _seed(job_dir: Path) -> None:
    (job_dir / "runs").mkdir(parents=True, exist_ok=True)
    db = RunDB(job_dir / "runs" / "zh.db")
    db.seed([UniqueString(uid=u, text=t, keys=k) for u, t, _, k in ROWS])
    for u, _t, target, _k in ROWS:
        db.record(u, status="mtpe", target=target, resolution="low_confidence")
    db.conn.close()


def _segments():
    return [{"id": i + 1, "uid": u, "source": t, "original_source": None,
             "keys": k, "target": tg, "version": 0, "status": "untouched",
             "note": None}
            for i, (u, t, tg, k) in enumerate(ROWS)]


def _fill(path: Path, decisions: dict) -> None:
    """Act as the vendor: decisions = {uid: (decision, modification, note)}."""
    from openpyxl import load_workbook
    wb = load_workbook(path)
    ws = wb.worksheets[0]
    header = [c.value for c in ws[1]]
    col = {name: i + 1 for i, name in enumerate(header)}
    for r in range(2, ws.max_row + 1):
        uid = ws.cell(r, col["Orbit8_ID"]).value
        if uid in decisions:
            decision, modification, note = decisions[uid]
            ws.cell(r, col["PE_Decision"]).value = decision
            ws.cell(r, col["PE_Modification"]).value = modification
            ws.cell(r, col["PE_Note"]).value = note
    wb.save(path)


# ------------------------------------------------------------------ units

def test_xlsx_round_trip_loses_nothing(tmp_path):
    path = pe_files.export_xlsx(_segments(), tmp_path / "pe.xlsx")
    _fill(path, {"u0000": ("Accept Translation", None, None),
                 "u0001": ("Reject&Modification", "按下{Text}跳跃！", "fixed verb"),
                 "u0002": ("Reject&Cannot Answer", None, None)})
    rows = {r.uid: r for r in pe_files.read_xlsx(path)}
    assert set(rows) == {u for u, *_ in ROWS}
    for uid, source, target, keys in ROWS:
        assert rows[uid].source == source and rows[uid].keys == keys
        assert rows[uid].version == 0
    assert (rows["u0000"].decision, rows["u0000"].target) == ("confirmed", "开始游戏")
    assert (rows["u0001"].decision, rows["u0001"].target, rows["u0001"].note) == \
        ("confirmed", "按下{Text}跳跃！", "fixed verb")
    assert (rows["u0002"].decision, rows["u0002"].target) == ("rejected", "第一行\n第二行")
    assert rows["u0003"].decision is None                     # undecided


def test_bad_rows_are_reported_not_guessed(tmp_path):
    path = pe_files.export_xlsx(_segments(), tmp_path / "pe.xlsx")
    _fill(path, {"u0000": ("Reject&Modification", "", None),
                 "u0001": ("Looks fine", None, None)})
    rows = {r.uid: r for r in pe_files.read_xlsx(path)}
    assert rows["u0000"].decision is None and "empty" in rows["u0000"].problem
    assert rows["u0001"].decision is None and "unknown" in rows["u0001"].problem
    with pytest.raises(pe_files.FileError):
        bad = tmp_path / "x.xlsx"
        from openpyxl import Workbook
        wb = Workbook()
        wb.active.append(["Foo", "Bar"])
        wb.save(bad)
        pe_files.read_xlsx(bad)


def test_jsonl_round_trip(tmp_path):
    path = pe_files.export_jsonl(_segments(), tmp_path / "pe.jsonl",
                                 source_lang="en", locale="zh")
    lines = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 5                                    # one per key
    assert {l["key"] for l in lines if l["uid"] == "u0000"} == {
        "UI_START", "UI_TITLE_START"}
    rows = pe_files.read_jsonl(path)
    pairs, unmatched = pe_files.match_rows(rows, _segments())
    assert unmatched == [] and all(r.target == s["target"] for r, s in pairs)


def test_matching_by_key_and_unique_source(tmp_path):
    segs = _segments()
    rows = [pe_files.ImportRow(line=1, target="x", decision="confirmed",
                               keys=["UI_TITLE_START"]),
            pe_files.ImportRow(line=2, target="y", decision="confirmed",
                               source="Press {Text} to jump!"),
            pe_files.ImportRow(line=3, target="z", decision="confirmed",
                               keys=["NOPE"])]
    pairs, unmatched = pe_files.match_rows(rows, segs)
    assert [s["uid"] for _r, s in pairs] == ["u0000", "u0001"]
    assert unmatched == [{"line": 3, "id": "NOPE"}]


def _progress():
    """A half-done session: one confirmed edit, one rejected with a note,
    one draft, one untouched."""
    segs = _segments()
    segs[0].update(status="confirmed", target="开始吧", version=2,
                   mt_target="开始游戏")
    segs[1].update(status="rejected", version=1, note="ask the dev",
                   mt_target=segs[1]["target"])
    segs[2].update(status="draft", target="第一行。\n第二行。", version=1,
                   mt_target="第一行\n第二行")
    segs[3].update(mt_target=segs[3]["target"])
    return segs


def test_export_is_prefilled_with_the_progress(tmp_path):
    from openpyxl import load_workbook
    path = pe_files.export_xlsx(_progress(), tmp_path / "pe.xlsx",
                                session_id="S1")
    ws = load_workbook(path).worksheets[0]
    header = [c.value for c in ws[1]]
    rows = {r[header.index("Orbit8_ID")]: dict(zip(header, r))
            for r in ws.iter_rows(min_row=2, values_only=True)}
    assert rows["u0000"]["PE_Decision"] == "Accept Translation"
    assert rows["u0000"]["Target_MT"] == "开始吧"           # current text
    assert rows["u0000"]["Orbit8_MT"] == "开始游戏"          # what MT said
    assert rows["u0001"]["PE_Decision"] == "Reject&Cannot Answer"
    assert rows["u0001"]["PE_Note"] == "ask the dev"
    assert not rows["u0002"]["PE_Decision"]
    assert rows["u0002"]["Orbit8_Status"] == "draft"
    assert not rows["u0003"]["PE_Decision"]
    assert {r["Orbit8_Session"] for r in rows.values()} == {"S1"}

    back = {r.uid: r for r in pe_files.read_xlsx(path)}
    assert (back["u0000"].decision, back["u0000"].target) == ("confirmed", "开始吧")
    assert (back["u0001"].decision, back["u0001"].note) == ("rejected", "ask the dev")
    assert (back["u0002"].decision, back["u0002"].target) == (
        "draft", "第一行。\n第二行。")
    assert back["u0003"].decision is None
    assert back["u0000"].session == "S1"


def test_reimporting_your_own_export_changes_nothing(tmp_path):
    segs = _progress()
    path = pe_files.export_xlsx(segs, tmp_path / "pe.xlsx", session_id="S1")
    saves = []
    result = pe_files.apply_rows(pe_files.read_xlsx(path), segs,
                                 save=lambda *a, **k: saves.append(k),
                                 filename="pe.xlsx", session_id="S1")
    assert saves == [] and result["unchanged"] == 3 and result["undecided"] == 1
    assert result["conflicts"] == []


def _fresh(segments):
    """The same strings as a NEW session: untouched, version 0, MT text."""
    return [{**s, "status": "untouched", "version": 0, "note": None,
             "target": s.get("mt_target") or s["target"]} for s in segments]


def test_progress_restores_into_a_new_session(tmp_path):
    path = pe_files.export_xlsx(_progress(), tmp_path / "pe.xlsx",
                                session_id="OLD")
    fresh = _fresh(_progress())
    fresh[3].update(status="draft", target="我先改了")    # edited here already
    saves = {}
    rows = pe_files.read_xlsx(path)
    # a vendor finished the untouched row meanwhile
    rows[3].decision, rows[3].target = "confirmed", "  有空格！ "
    result = pe_files.apply_rows(
        rows, fresh, filename="pe.xlsx", session_id="NEW",
        save=lambda seg, **k: saves.__setitem__(seg["uid"], k))
    assert saves["u0000"]["status"] == "confirmed"
    assert saves["u0000"]["target"] == "开始吧"
    assert saves["u0000"]["origin_detail"]["from_session"] == "OLD"
    assert (saves["u0001"]["status"], saves["u0001"]["note"]) == (
        "rejected", "ask the dev")
    assert (saves["u0002"]["status"], saves["u0002"]["target"]) == (
        "draft", "第一行。\n第二行。")
    assert (result["confirmed"], result["rejected"],
            result["restored_drafts"]) == (1, 1, 1)
    # versions from another session are not conflicts; local edits are
    assert [c["uid"] for c in result["conflicts"]] == ["u0003"]
    assert "already edited" in result["conflicts"][0]["reason"]


def test_a_row_from_another_job_is_matched_by_key_not_uid(tmp_path):
    """uids are per job: u0001 elsewhere may be a different string."""
    segs = [{"id": 1, "uid": "u0001", "source": "Quit", "keys": ["UI_QUIT"],
             "target": "退出", "version": 0, "status": "untouched",
             "note": None},
            {"id": 2, "uid": "u0007", "source": "Start Game",
             "keys": ["UI_START"], "target": "开始游戏", "version": 0,
             "status": "untouched", "note": None}]
    row = pe_files.ImportRow(line=2, target="开始吧", decision="confirmed",
                             uid="u0001", keys=["UI_START"],
                             source="Start Game", session="OTHER")
    pairs, _ = pe_files.match_rows([row], segs, session_id="HERE")
    assert pairs[0][1]["uid"] == "u0007"


def test_glossary_progress_removed_and_added_terms(tmp_path):
    terms = [
        {"id": 1, "uid": "term:Flute", "source": "Flute", "keys": ["Flute"],
         "target": "笛子", "mt_target": "笛子", "version": 1,
         "status": "removed", "note": None, "domain": "item"},
        {"id": 2, "uid": "term:Sacred Flute", "source": "Sacred Flute",
         "keys": ["Sacred Flute"], "target": "圣笛", "mt_target": "",
         "version": 2, "status": "confirmed", "note": "split", "added": True,
         "domain": "item", "resolution": "separate_term"},
    ]
    path = pe_files.export_xlsx(terms, tmp_path / "g.xlsx", session_id="G1",
                                kind="glossary")
    rows = {r.uid: r for r in pe_files.read_xlsx(path)}
    assert rows["term:Flute"].decision == "removed"
    added = rows["term:Sacred Flute"]
    assert (added.added, added.term_type, added.resolution) == (
        True, "item", "separate_term")

    fresh = [{**terms[0], "status": "untouched", "version": 0}]
    created, saves = [], {}

    def add_term(row):
        created.append(row.source)
        return {"id": 9, "uid": f"term:{row.source}", "source": row.source,
                "keys": [row.source], "target": row.target, "version": 1,
                "status": "draft", "note": row.note}

    result = pe_files.apply_rows(
        list(rows.values()), fresh, filename="g.xlsx", session_id="G2",
        kind="glossary", add_term=add_term,
        save=lambda seg, **k: saves.__setitem__(seg["uid"], k))
    assert created == ["Sacred Flute"] and result["added"] == 1
    assert saves["term:Flute"]["status"] == "removed"
    assert saves["term:Sacred Flute"]["status"] == "confirmed"
    assert saves["term:Sacred Flute"]["resolution"] == "separate_term"
    assert result["unmatched"] == []
    # a sentence session cannot remove a string
    sentence = pe_files.apply_rows(
        [rows["term:Flute"]], fresh, filename="g.xlsx", session_id="G1",
        save=lambda *a, **k: None)
    assert "glossary" in sentence["problems"][0]["problem"]


def test_jsonl_carries_drafts_and_notes(tmp_path):
    path = pe_files.export_jsonl(_progress(), tmp_path / "pe.jsonl",
                                 source_lang="en", locale="zh",
                                 session_id="S1")
    rows = {r.uid: r for r in pe_files.read_jsonl(path)}
    assert rows["u0002"].decision == "draft"
    assert rows["u0001"].note == "ask the dev"
    assert rows["u0003"].decision is None
    assert rows["u0000"].session == "S1" and rows["u0000"].version == 2


# -------------------------------------------------------------------- API

fastapi = pytest.importorskip("fastapi")


@pytest.fixture()
def client(tmp_path: Path):
    from fastapi.testclient import TestClient

    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    jobs = tmp_path / "jobs"
    return TestClient(create_app(jobs_root=jobs,
                                 runner=JobRunner(jobs, dry_run=True)))


def _job(client, *, files=None) -> str:
    files = files or {"file": ("s.json", io.BytesIO(b'{"K":"v"}'))}
    r = client.post("/jobs", files=files,
                    data={"game": "Demo Game", "source_lang": "en",
                          "target_locales": "zh", "autostart": "false"})
    jid = r.json()["job_id"]
    _seed(client.app.state.jobs_root / jid)
    return jid


def _download(client, exported, tmp_path) -> Path:
    item = exported["files"][0]
    r = client.get(item["download"])
    assert r.status_code == 200
    path = tmp_path / item["name"]
    path.write_bytes(r.content)
    return path


def test_vendor_round_trip(client, tmp_path):
    jid = _job(client)
    sid = client.post(f"/jobs/{jid}/pe/sessions",
                      json={"locale": "zh", "scope": "all"}).json()["id"]
    exported = client.post(f"/pe/sessions/{sid}/export",
                           json={"format": "xlsx"}).json()
    form = _download(client, exported, tmp_path)
    # listed in the job's Files, in 30-deliverables
    listed = client.get(f"/jobs/{jid}/files").json()
    mine = [f for f in listed if f["filename"] == form.name]
    assert mine and mine[0]["path"].startswith("30-deliverables/")
    assert mine[0]["kind"] == "translation"

    items = {s["uid"]: s for s in
             client.get(f"/pe/sessions/{sid}/segments").json()["items"]}
    # someone edits u0003 in Orbit8 after the export
    client.put(f"/pe/segments/{items['u0003']['id']}", json={
        "target": "改过了", "status": "draft", "base_version": 0})
    _fill(form, {
        "u0000": ("Accept Translation", None, None),
        "u0001": ("Reject&Modification", "按跳！", None),        # drops {Text}
        "u0002": ("Reject&Cannot Answer", None, "two lines or one?"),
        "u0003": ("Reject&Modification", "供应商版本", None),
    })
    with form.open("rb") as fh:
        r = client.post(f"/pe/sessions/{sid}/import",
                        files={"file": (form.name, fh)})
    assert r.status_code == 200, r.text
    result = r.json()
    assert (result["confirmed"], result["rejected"]) == (1, 1)
    assert [d["uid"] for d in result["drafts"]] == ["u0001"]   # QA: placeholder
    assert [c["uid"] for c in result["conflicts"]] == ["u0003"]
    after = {s["uid"]: s for s in
             client.get(f"/pe/sessions/{sid}/segments").json()["items"]}
    assert after["u0000"]["status"] == "confirmed"
    assert (after["u0001"]["status"], after["u0001"]["target"]) == ("draft", "按跳！")
    assert after["u0002"]["status"] == "rejected"
    assert after["u0002"]["note"] == "two lines or one?"
    assert after["u0003"]["target"] == "改过了"                 # not overwritten
    rev = client.get(f"/pe/segments/{after['u0000']['id']}/revisions").json()[-1]
    assert rev["origin"] == "import" and rev["origin_detail"]["file"] == form.name


def test_standalone_po_session_and_po_delivery(client, tmp_path):
    po = (
        'msgid ""\nmsgstr ""\n"Project-Id-Version: Demo\\n"\n'
        '"PO-Revision-Date: 2026-11-01 00:00\\n"\n"Language: zh-Hans\\n"\n'
        '"Content-Type: text/plain; charset=UTF-8\\n"\n'
        '"Content-Transfer-Encoding: 8bit\\n"\n\n'
        '#: /Game/UI/Title\nmsgctxt ",KEY_START"\nmsgid "Start Game"\nmsgstr "开始"\n\n'
        'msgctxt ",KEY_START_2"\nmsgid "Start Game"\nmsgstr "开始"\n\n'
        'msgctxt ",KEY_QUIT"\nmsgid "Quit"\nmsgstr ""\n')
    r = client.post("/pe/sessions/import",
                    files={"file": ("game_zh.po", io.BytesIO(po.encode()))},
                    data={"locale": "zh", "source_lang": "en"})
    assert r.status_code == 201, r.text
    session = r.json()
    assert session["job_id"].startswith("file:") and session["segment_count"] == 2
    assert any(s["id"] == session["id"]
               for s in client.get("/pe/sessions?kind=file").json())
    items = {s["source"]: s for s in
             client.get(f"/pe/sessions/{session['id']}/segments").json()["items"]}
    assert items["Start Game"]["keys"] == [",KEY_START", ",KEY_START_2"]
    # no job: assist still works (no glossary / job TM)
    assert client.get(f"/pe/segments/{items['Quit']['id']}/assist").status_code == 200
    client.put(f"/pe/segments/{items['Start Game']['id']}", json={
        "target": "开始游戏", "status": "confirmed", "base_version": 0})
    out = client.post(f"/pe/sessions/{session['id']}/export",
                      json={"format": "po"}).json()
    assert out["report"]["applied"] >= 1 and not out["report"]["blocked"]
    delivered = _download(client, out, tmp_path).read_text(encoding="utf-8")
    assert delivered.count('msgstr "开始游戏"') == 2
    assert 'msgid "Quit"\nmsgstr ""' in delivered


def test_standalone_jsonl_session_approves_without_write_back(client):
    lines = "\n".join(json.dumps({"key": k, "source_text": s, "target_text": t},
                                 ensure_ascii=False)
                      for k, s, t in (("A", "Hello", "你好"), ("B", "Bye", "再见")))
    session = client.post("/pe/sessions/import",
                          files={"file": ("pairs.jsonl", io.BytesIO(lines.encode()))},
                          data={"locale": "zh"}).json()
    sid = session["id"]
    for seg in client.get(f"/pe/sessions/{sid}/segments").json()["items"]:
        client.put(f"/pe/segments/{seg['id']}", json={
            "target": seg["target"], "status": "confirmed", "base_version": 0})
    assert client.post(f"/pe/sessions/{sid}/submit").status_code == 200
    approved = client.post(f"/pe/sessions/{sid}/approve", json={}).json()
    assert approved["status"] == "approved" and approved["written_back_at"] is None


def test_upload_guards(client):
    r = client.post("/pe/sessions/import",
                    files={"file": ("notes.txt", io.BytesIO(b"hi"))},
                    data={"locale": "zh"})
    assert r.status_code == 400
    r = client.post("/pe/sessions/import",
                    files={"file": ("x.jsonl", io.BytesIO(b"not json"))},
                    data={"locale": "zh"})
    assert r.status_code == 422
    r = client.post("/pe/sessions/import",
                    files={"file": ("x.jsonl", io.BytesIO(b"{}"))},
                    data={"locale": "../etc"})
    assert r.status_code == 400
    jid = _job(client)
    sid = client.post(f"/jobs/{jid}/pe/sessions", json={"locale": "zh"}).json()["id"]
    assert client.get(f"/pe/sessions/{sid}/download?name=../../pe.db").status_code == 404


def test_half_done_session_downloaded_deleted_and_restored(client, tmp_path):
    """The whole loop: work half done, download it, delete the session,
    start a new one from the file — the progress is back."""
    jid = _job(client)
    sid = client.post(f"/jobs/{jid}/pe/sessions",
                      json={"locale": "zh", "scope": "all"}).json()["id"]
    items = {s["uid"]: s for s in
             client.get(f"/pe/sessions/{sid}/segments").json()["items"]}
    for uid, body in {
            "u0000": {"target": "开始吧", "status": "confirmed"},
            "u0002": {"target": "第一行。\n第二行。", "status": "draft"},
            "u0003": {"target": items["u0003"]["target"], "status": "rejected",
                      "note": "spacing?"}}.items():
        r = client.put(f"/pe/segments/{items[uid]['id']}",
                       json={**body, "base_version": 0})
        assert r.status_code == 200, r.text
    form = _download(client, client.post(f"/pe/sessions/{sid}/export",
                                         json={"format": "xlsx"}).json(),
                     tmp_path)
    assert client.delete(f"/pe/sessions/{sid}").status_code == 200
    assert client.get(f"/pe/sessions/{sid}").status_code == 404

    new = client.post(f"/jobs/{jid}/pe/sessions",
                      json={"locale": "zh", "scope": "all"}).json()["id"]
    with form.open("rb") as fh:
        r = client.post(f"/pe/sessions/{new}/import",
                        files={"file": (form.name, fh)})
    assert r.status_code == 200, r.text
    result = r.json()
    assert (result["confirmed"], result["rejected"],
            result["restored_drafts"]) == (1, 1, 1), result
    assert result["conflicts"] == [] and result["unmatched"] == []
    after = {s["uid"]: s for s in
             client.get(f"/pe/sessions/{new}/segments").json()["items"]}
    assert (after["u0000"]["status"], after["u0000"]["target"]) == (
        "confirmed", "开始吧")
    assert (after["u0002"]["status"], after["u0002"]["target"]) == (
        "draft", "第一行。\n第二行。")
    assert (after["u0003"]["status"], after["u0003"]["note"]) == (
        "rejected", "spacing?")
    assert after["u0001"]["status"] == "untouched"
    # importing the same file again changes nothing
    with form.open("rb") as fh:
        again = client.post(f"/pe/sessions/{new}/import",
                            files={"file": (form.name, fh)}).json()
    assert again["unchanged"] == 3 and again["conflicts"] == []
