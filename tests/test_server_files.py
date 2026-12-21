"""`/jobs/{id}/files`: every file a job holds or produced, in any format,
including deliverables its chat tools wrote outside the job folder."""
from __future__ import annotations

import io
import json
import os
import time
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient          # noqa: E402

from orbit8 import outputs                         # noqa: E402
from orbit8.controller import Job                  # noqa: E402
from orbit8.orchestrator import ChatOrchestrator   # noqa: E402
from orbit8.schemas import IntakeBrief             # noqa: E402
from orbit8.server.app import create_app           # noqa: E402
from orbit8.server.runner import JobRunner         # noqa: E402

XLSX = ("application/vnd.openxmlformats-officedocument."
        "spreadsheetml.sheet")


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    runner = JobRunner(tmp_path / "jobs", dry_run=True)
    return TestClient(create_app(jobs_root=tmp_path / "jobs", runner=runner))


def _upload(client: TestClient) -> str:
    r = client.post(
        "/jobs",
        files={"file": ("strings.json",
                        io.BytesIO(json.dumps({"K1": "text"}).encode()),
                        "application/json")},
        data={"game": "G", "source_lang": "zh", "target_locales": "ja,ko",
              "autostart": "false"})
    assert r.status_code == 201
    return r.json()["job_id"]


def _paths(client: TestClient, jid: str) -> dict:
    r = client.get(f"/jobs/{jid}/files")
    assert r.status_code == 200
    return {f["path"]: f for f in r.json()}


def _project(client: TestClient) -> Path:
    return client.app.state.jobs_root.resolve().parent


# ----------------------------------------------------------------- listing

def test_fresh_job_lists_intake_and_source(client: TestClient):
    jid = _upload(client)
    files = _paths(client, jid)
    intake = files[f"jobs/{jid}/s0/intake.json"]
    assert intake["kind"] == "stage" and intake["stage"] == 0
    source = files[f"jobs/{jid}/10-received/strings.json"]
    assert source["kind"] == "source" and source["ext"] == "json"
    # controller state is not a file anyone downloads
    assert not any(p.endswith("job.json") for p in files)


def test_non_json_stage_files_are_listed(client: TestClient):
    jid = _upload(client)
    job_dir = client.app.state.jobs_root / jid
    (job_dir / "s7").mkdir()
    (job_dir / "s7" / "translated.ja.jsonl").write_text('{"k": "v"}\n')
    attempt = job_dir / "s5" / "attempt-02"
    attempt.mkdir(parents=True)
    (attempt / "report.ja.json").write_text("{}")
    (job_dir / "runs").mkdir()
    (job_dir / "runs" / "ja.db").write_bytes(b"sqlite")

    files = _paths(client, jid)
    t = files[f"jobs/{jid}/s7/translated.ja.jsonl"]
    assert (t["ext"], t["kind"], t["locale"], t["stage"]) == (
        "jsonl", "translation", "ja", 7)
    r = files[f"jobs/{jid}/s5/attempt-02/report.ja.json"]
    assert (r["stage"], r["attempt"], r["kind"]) == (5, 2, "lqa_report")
    assert not any("/runs/" in p for p in files)


def test_recorded_deliverables_outside_job_are_listed(client: TestClient):
    jid = _upload(client)
    out = _project(client) / "30-deliverables" / "20261112-lqa-report"
    out.mkdir(parents=True)
    xlsx = out / "G_Bug_Report_ja.xlsx"
    xlsx.write_bytes(b"PK\x03\x04fake-xlsx")
    md = out / "G_LQA_Summary_ja.md"
    md.write_text("# Summary\n")
    outputs.record_outputs(client.app.state.jobs_root / jid, [xlsx, md],
                           tool="lqa_report", locale="ja")

    files = _paths(client, jid)
    rel = "30-deliverables/20261112-lqa-report/G_Bug_Report_ja.xlsx"
    assert files[rel]["kind"] == "lqa_report"
    assert files[rel]["locale"] == "ja"
    assert files[rel]["ext"] == "xlsx"
    assert "30-deliverables/20261112-lqa-report/G_LQA_Summary_ja.md" in files


def test_other_jobs_deliverables_are_not_listed(client: TestClient):
    """30-deliverables/ is shared by the whole project; a job lists only
    what its own manifest recorded."""
    mine, theirs = _upload(client), _upload(client)
    out = _project(client) / "30-deliverables"
    out.mkdir()
    (out / "theirs.xlsx").write_bytes(b"x")
    outputs.record_outputs(client.app.state.jobs_root / theirs,
                           [out / "theirs.xlsx"], tool="lqa_report")
    assert "30-deliverables/theirs.xlsx" in _paths(client, theirs)
    assert "30-deliverables/theirs.xlsx" not in _paths(client, mine)
    r = client.get(f"/jobs/{mine}/files/download",
                   params={"path": "30-deliverables/theirs.xlsx"})
    assert r.status_code == 404


def test_manifest_entry_for_a_deleted_file_is_dropped(client: TestClient):
    jid = _upload(client)
    f = _project(client) / "gone.md"
    f.write_text("x")
    outputs.record_outputs(client.app.state.jobs_root / jid, [f],
                           tool="compare_po")
    f.unlink()
    assert "gone.md" not in _paths(client, jid)


# ---------------------------------------------------------------- download

def test_download_serves_real_type_and_name(client: TestClient):
    jid = _upload(client)
    out = _project(client) / "40-reference" / "glossary"
    out.mkdir(parents=True)
    xlsx = out / "glossary_terms.xlsx"
    xlsx.write_bytes(b"PK\x03\x04data")
    outputs.record_outputs(client.app.state.jobs_root / jid, [xlsx],
                           tool="update_glossary")

    r = client.get(f"/jobs/{jid}/files/download",
                   params={"path": "40-reference/glossary/glossary_terms.xlsx"})
    assert r.status_code == 200
    assert r.headers["content-type"] == XLSX
    assert 'filename="glossary_terms.xlsx"' in r.headers["content-disposition"]
    assert r.content == b"PK\x03\x04data"


def test_download_markdown_inside_job(client: TestClient):
    jid = _upload(client)
    exports = client.app.state.jobs_root / jid / "exports"
    exports.mkdir()
    (exports / "notes.md").write_text("# hi\n")
    r = client.get(f"/jobs/{jid}/files/download",
                   params={"path": f"jobs/{jid}/exports/notes.md"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")


@pytest.mark.parametrize("path", [
    "../../etc/passwd",
    "/etc/passwd",
    "jobs/{jid}/../../outside.txt",
    "jobs/{jid}/job.json",
    "jobs/{jid}/runs/ja.db",
    "unrecorded.md",
    "",
])
def test_download_refuses_everything_else(client: TestClient, path: str):
    jid = _upload(client)
    root = client.app.state.jobs_root
    (root / jid / "runs").mkdir(exist_ok=True)
    (root / jid / "runs" / "ja.db").write_bytes(b"x")
    (_project(client) / "unrecorded.md").write_text("x")
    (_project(client).parent / "outside.txt").write_text("x")
    r = client.get(f"/jobs/{jid}/files/download",
                   params={"path": path.format(jid=jid)})
    assert r.status_code in (404, 422)


# ------------------------------------------------------- output detection

def test_written_files_ignores_untouched_inputs(tmp_path: Path):
    src = tmp_path / "in" / "source.po"
    src.parent.mkdir()
    src.write_text("old")
    neighbour = tmp_path / "in" / "other.po"
    neighbour.write_text("old")
    old = time.time() - 60
    os.utime(src, (old, old))
    os.utime(neighbour, (old, old))

    since = outputs.now()
    out = tmp_path / "out"
    out.mkdir()
    (out / "report.xlsx").write_text("new")
    (out / "report_summary.md").write_text("new")   # companion, unnamed

    found = outputs.written_files(
        {"po": str(src)}, json.dumps({"report": str(out / "report.xlsx")}),
        since=since, resolve=lambda raw: Path(raw))
    assert {p.name for p in found} == {"report.xlsx", "report_summary.md"}


def test_written_files_records_in_place_edit(tmp_path: Path):
    glossary = tmp_path / "glossary.json"
    since = outputs.now()
    glossary.write_text("{}")
    found = outputs.written_files({"glossary": str(glossary)}, "{}",
                                  since=since, resolve=lambda raw: Path(raw))
    assert found == [glossary.resolve()]


@pytest.mark.parametrize("name,kind,locale", [
    ("G_Bug_Report_ja.xlsx", "lqa_report", "ja"),
    ("tech_summary_ko.md", "lqa_report", "ko"),
    ("glossary.v1.zh-CN.json", "glossary", "zh-CN"),
    ("glossary_terms.xlsx", "glossary", None),
    ("translated.ja.jsonl", "translation", "ja"),
    ("strings.json", "stage", None),
])
def test_classify_and_locale(name, kind, locale):
    assert outputs.classify(name) == kind
    assert outputs.locale_of(name) == locale


# ------------------------------------------------- orchestrator integration

class _Scripted:
    name = "scripted"
    model = "test"
    tokens_spent = 0.0

    def __init__(self, outputs_):
        self.outputs = list(outputs_)

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        return self.outputs.pop(0)


def _po(path: Path, msgstr: str) -> Path:
    path.write_text(
        'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
        f'msgctxt "K1"\nmsgid "你好"\nmsgstr "{msgstr}"\n', encoding="utf-8")
    return path


def test_chat_tool_outputs_reach_the_listing(tmp_path: Path):
    """End to end: a chat tool writes a report outside the job folder and
    the files API lists it without anyone touching the manifest."""
    jobs = tmp_path / "jobs"
    project = tmp_path
    (project / "20-work").mkdir()
    old = _po(project / "20-work" / "old.po", "Hi")
    new = _po(project / "20-work" / "new.po", "Hello")
    aged = time.time() - 60                 # inputs predate the call
    for f in (old, new):
        os.utime(f, (aged, aged))
    intake = IntakeBrief(game="G", source_lang="zh", target_locales=["en"])
    job = Job.init(jobs, "j1", intake=intake, source_files=[str(new)])

    call = json.dumps({"tool": "compare_po", "args": {
        "old": str(old), "new": str(new), "out_dir": "30-deliverables/cmp"}})
    done = json.dumps({"tool": "respond", "args": {}, "message": "done"})
    ChatOrchestrator(job, _Scripted([call, done]), operator="t",
                     dry_run=True).turn("compare them")

    listed = outputs.list_job_files(job.store.job_dir, project)
    reports = [f for f in listed if f["path"].startswith("30-deliverables/")]
    assert reports, listed
    assert all(f["tool"] == "compare_po" for f in reports)
    # the inputs were only read, so they are not outputs
    assert not any(f["path"].startswith("20-work/") for f in listed)
