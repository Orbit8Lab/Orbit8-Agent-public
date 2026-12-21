"""Several source files per job, .zip upload, and confirming a
spreadsheet's columns before ingest (server/sources_api.py)."""
from __future__ import annotations

import io
import json
import zipfile

import pytest

fastapi = pytest.importorskip("fastapi")

from orbit8.controller import Job                          # noqa: E402

FORM = {"game": "Demo", "source_lang": "en", "target_locales": "zh"}


@pytest.fixture()
def client(tmp_path):
    from fastapi.testclient import TestClient

    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    jobs = tmp_path / "jobs"
    return TestClient(create_app(jobs_root=jobs,
                                 runner=JobRunner(jobs, dry_run=True)))


def _xlsx_bytes(rows) -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    for row in rows:
        wb.active.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _zip(members: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _create(client, files, autostart="false"):
    return client.post("/jobs", files=files, data={**FORM, "autostart": autostart})


def test_several_files_in_any_format(client):
    files = [
        ("files", ("ui.json", io.BytesIO(b'{"menu": {"start": "Start"}}'))),
        ("files", ("items.xlsx", io.BytesIO(_xlsx_bytes(
            [["Key", "English", "Notes"], ["SWORD", "Sword", "weapon"]])))),
        ("files", ("dialog.po", io.BytesIO(
            b'msgctxt ",D1"\nmsgid "Hello"\nmsgstr ""\n'))),
    ]
    r = _create(client, files)
    assert r.status_code == 201, r.text
    jid = r.json()["job_id"]
    src = client.get(f"/jobs/{jid}/sources").json()
    assert [(f["file"], f["format"], f["status"], f["count"]) for f in src["files"]] == [
        ("ui.json", "json", "ok", 1), ("items.xlsx", "xlsx", "ok", 1),
        ("dialog.po", "po", "ok", 1)]
    assert src["ready"] is True and src["total"] == 3
    assert src["files"][1]["sample"][0] == {"key": "SWORD", "text": "Sword",
                                            "context": "Notes: weapon"}


def test_zip_is_unpacked_safely(client):
    data = _zip({"pack/ui.json": '{"A": "Start"}',
                 "pack/sub/items.csv": "Key,Source\nB,Sword\n",
                 "pack/readme.pdf": "%PDF", "__MACOSX/pack/._ui.json": "x",
                 "pack/.hidden.json": "{}"})
    r = _create(client, {"file": ("drop.zip", io.BytesIO(data))})
    assert r.status_code == 201, r.text
    src = client.get(f"/jobs/{r.json()['job_id']}/sources").json()
    assert sorted(f["file"] for f in src["files"]) == [
        "drop/pack/sub/items.csv", "drop/pack/ui.json"]
    assert src["skipped"] == ["pack/readme.pdf"] and src["total"] == 2

    evil = _zip({"../../etc/evil.json": "{}"})
    r = _create(client, {"file": ("evil.zip", io.BytesIO(evil))})
    assert r.status_code == 400 and "unsafe path" in r.json()["detail"]
    empty = _zip({"notes.txt": "hi"})
    r = _create(client, {"file": ("empty.zip", io.BytesIO(empty))})
    assert r.status_code == 400 and "no source files" in r.json()["detail"]


def test_unsure_spreadsheet_waits_for_columns_then_ingests(client):
    csv = "a,b,c\nx1,Hello there friend,menu\nx2,Goodbye,menu\n"
    r = _create(client, {"file": ("dump.csv", io.BytesIO(csv.encode()))},
                autostart="true")
    jid = r.json()["job_id"]
    assert r.json()["run_state"] == "idle"              # not started: needs mapping
    src = client.get(f"/jobs/{jid}/sources").json()
    assert src["ready"] is False and src["blocking"] == ["dump.csv"]
    sheet = src["files"][0]["sheets"][0]
    assert sheet["headers"] == ["a", "b", "c"] and sheet["confidence"] == "low"

    saved = client.put(f"/jobs/{jid}/sources/mapping", json={
        "file": "dump.csv",
        "mapping": {"header_row": 1, "key": "a", "source": "b", "context": ["c"]}}).json()
    assert saved["ready"] is True and saved["files"][0]["mapping_saved"] is True
    assert saved["files"][0]["sample"][0]["text"] == "Hello there friend"

    job = Job(client.app.state.jobs_root, jid)
    for _ in range(50):                                  # through INGEST
        if job.store.exists(1, "strings"):
            break
        if job.derive().gate:
            job.approve(job.derive().gate, by="t")
        else:
            job.next_step(dry_run=True)
    from orbit8.schemas import SourceBatch
    strings = job.store.read(1, "strings", SourceBatch).records
    assert [(s.key, s.text, s.context) for s in strings] == [
        ("x1", "Hello there friend", "c: menu"), ("x2", "Goodbye", "c: menu")]
    # fixed once ingested
    assert client.put(f"/jobs/{jid}/sources/mapping", json={
        "file": "dump.csv", "mapping": None}).status_code == 409


def test_add_and_remove_files_before_ingest(client):
    r = _create(client, {"file": ("ui.json", io.BytesIO(b'{"A": "Start"}'))})
    jid = r.json()["job_id"]
    added = client.post(f"/jobs/{jid}/sources", files=[
        ("files", ("ui.json", io.BytesIO(b'{"A": "Begin"}'))),       # same name
        ("files", ("more.strings", io.BytesIO(b'"B" = "Quit";')))]).json()
    names = [f["file"] for f in added["files"]]
    assert names == ["ui.json", "ui-2.json", "more.strings"]
    assert added["key_clashes"] == ["A"]          # same key, different text
    left = client.delete(f"/jobs/{jid}/sources", params={"file": "ui-2.json"}).json()
    assert [f["file"] for f in left["files"]] == ["ui.json", "more.strings"]
    assert left["key_clashes"] == []
    assert client.delete(f"/jobs/{jid}/sources", params={"file": "nope"}).status_code == 404
    client.delete(f"/jobs/{jid}/sources", params={"file": "more.strings"})
    assert client.delete(f"/jobs/{jid}/sources",
                         params={"file": "ui.json"}).status_code == 400


def test_no_file_is_a_clear_error(client):
    r = client.post("/jobs", data={**FORM, "autostart": "false"})
    assert r.status_code in (400, 422)
