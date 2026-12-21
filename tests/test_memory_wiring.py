"""#55: the memory the system has must reach the agents that use it.

- Stage playbooks ship in the image and the web chat loads them.
- The web chat gets this job's episodic memory and writes its own trace.
- A stored source adapter is keyed by the file's LAYOUT, not its suffix.
- The source adapter is told the job's source language.
"""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from orbit8.codegen import (AdapterRecord, adapter_name, layout_fingerprint,
                            source_context)
from orbit8.controller import Job
from orbit8.schemas import IntakeBrief
from orbit8.skill_docs import SKILLS_DIR_ENV, default_skills_dir

REPO = Path(__file__).resolve().parent.parent

TAB_ADAPTER = """\
import json, sys
rows = []
for line in open(sys.argv[1], encoding="utf-8"):
    if "\\t" in line:
        k, v = line.rstrip("\\n").split("\\t", 1)
        rows.append({"key": k, "text": v})
print(json.dumps(rows, ensure_ascii=False))
"""
EQ_ADAPTER = TAB_ADAPTER.replace('"\\t"', '" = "')


class Scripted:
    name, model, tokens_spent = "scripted", "test", 0.0

    def __init__(self, outputs):
        self.outputs, self.prompts = list(outputs), []

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        self.prompts.append(user)
        return self.outputs.pop(0)


def _w(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


# ------------------------------------------------------ layout fingerprint

def test_same_layout_different_content_shares_a_fingerprint(tmp_path):
    a = _w(tmp_path / "a.dat", '"START" = "Start";\n"QUIT" = "Quit game";\n')
    b = _w(tmp_path / "b.dat", '"HELLO" = "Hello there, friend";\n')
    c = _w(tmp_path / "c.dat", "START\tStart\nQUIT\tQuit\n")
    assert layout_fingerprint(a) == layout_fingerprint(b)
    assert layout_fingerprint(a) != layout_fingerprint(c)
    assert adapter_name(a).startswith("adapter_dat_")


def test_two_xlsx_layouts_get_different_names(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")

    def book(name, header, rows):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        ws.append(header)
        for row in rows:
            ws.append(row)
        wb.save(tmp_path / name)
        return tmp_path / name

    v1 = book("v1.xlsx", ["ID", "Text"], [["A", "Start"]])
    v2 = book("v2.xlsx", ["ID", "Text"], [["B", "Quit"], ["C", "Back"]])
    other = book("o.xlsx", ["Speaker", "Line", "Note"], [["NPC", "Hi", ""]])
    assert adapter_name(v1) == adapter_name(v2)           # next drop reuses
    assert adapter_name(v1) != adapter_name(other)        # new layout


# --------------------------------------------------- controller fallback

def _job(tmp_path, files):
    intake = IntakeBrief(game="G", source_lang="zh", target_locales=["en"])
    return Job.init(tmp_path / "jobs", "j1", intake=intake,
                    source_files=[str(f) for f in files])


def test_two_layouts_in_one_job_each_get_their_own_adapter(tmp_path):
    tab = _w(tmp_path / "ui.dat", "UI_START\t开始\n")
    eq = _w(tmp_path / "dlg.dat", "DLG_1 = 你好\n")
    job = _job(tmp_path, [tab, eq])
    provider = Scripted([TAB_ADAPTER, EQ_ADAPTER])
    fallback = job._adapter_fallback(provider, dry_run=False)
    assert [(r.key, r.text) for r in fallback(tab)] == [("UI_START", "开始")]
    # Before #55 this re-ran the tab script ("adapter_dat") and the
    # second file came back empty or wrong.
    assert [(r.key, r.text) for r in fallback(eq)] == [("DLG_1", "你好")]
    assert provider.outputs == []                         # two generations
    stored = job.store.read(1, adapter_name(eq), AdapterRecord)
    assert stored.layout == layout_fingerprint(eq)


def test_the_next_drop_with_the_same_layout_needs_no_model(tmp_path):
    first = _w(tmp_path / "ui.dat", "UI_START\t开始\n")
    job = _job(tmp_path, [first])
    provider = Scripted([TAB_ADAPTER])
    fallback = job._adapter_fallback(provider, dry_run=False)
    fallback(first)
    drop2 = _w(tmp_path / "ui2.dat", "UI_QUIT\t退出\nUI_BACK\t返回\n")
    assert [r.key for r in fallback(drop2)] == ["UI_QUIT", "UI_BACK"]
    assert len(provider.prompts) == 1


def test_the_adapter_is_told_the_source_language(tmp_path):
    path = _w(tmp_path / "ui.dat", "UI_START\t开始\n")
    job = _job(tmp_path, [path])
    provider = Scripted([TAB_ADAPTER])
    job._adapter_fallback(provider, dry_run=False)(path)
    prompt = provider.prompts[0]
    assert "The SOURCE language is zh" in prompt
    assert "ui.dat" in prompt and "'G'" in prompt


def test_source_context_includes_operator_notes(tmp_path):
    text = source_context(tmp_path / "x.dat", source_lang="ja",
                          target_locales=["en", "ko"], notes="skip 説明")
    assert "ja" in text and "en, ko" in text and "skip 説明" in text


# ------------------------------------------------------------ playbooks

def test_skills_dir_can_be_set_by_environment(monkeypatch, tmp_path):
    monkeypatch.setenv(SKILLS_DIR_ENV, str(tmp_path))
    assert default_skills_dir() == tmp_path
    monkeypatch.delenv(SKILLS_DIR_ENV)
    assert default_skills_dir() == REPO / "docs" / "skills"


def test_the_image_ships_the_playbooks():
    """The Dockerfile copied only src/ and .dockerignore excluded docs/
    and *.md, so the deployed agent had no playbooks. Last match wins in
    .dockerignore, so the re-include must come after both exclusions."""
    dockerfile = (REPO / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY docs/skills/ ./docs/skills/" in dockerfile
    assert "/app/docs/skills /app/docs/skills" in dockerfile
    assert "ORBIT8_SKILLS_DIR=/app/docs/skills" in dockerfile
    lines = [line.strip() for line in
             (REPO / ".dockerignore").read_text().splitlines()]
    reinclude = lines.index("!docs/skills/**")
    assert reinclude > lines.index("docs/") and reinclude > lines.index("*.md")


# ------------------------------------------------------------- web chat

@pytest.fixture
def app(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from orbit8.server import chat
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.setattr(chat, "build_provider",
                        lambda *a, **k: Scripted([]))
    runner = JobRunner(tmp_path / "jobs", dry_run=True)
    return create_app(jobs_root=tmp_path / "jobs", runner=runner)


def _web_job(app):
    from fastapi.testclient import TestClient
    client = TestClient(app)
    r = client.post("/jobs",
                    files={"file": ("s.json", io.BytesIO(b'{"K":"v"}'))},
                    data={"game": "G", "source_lang": "zh",
                          "target_locales": "en", "autostart": "false"})
    return client, r.json()["job_id"]


def test_health_reports_the_loaded_playbooks(app):
    client, _ = _web_job(app)
    assert client.get("/health").json()["playbooks"] >= 10


def test_the_web_chat_agent_has_playbook_and_episodic_memory(app, tmp_path):
    _, jid = _web_job(app)
    job = Job(tmp_path / "jobs", jid)
    # an earlier session of this job inspected a file
    traces = job.store.job_dir / "chat-traces"
    traces.mkdir(parents=True)
    (traces / "web-old.jsonl").write_text(json.dumps(
        {"event": "tool", "turn": 1, "tool": "inspect_file",
         "args": {"path": "dialogue.xlsx"}}) + "\n", encoding="utf-8")

    agent = app.state.chat_build(job)
    assert agent.skills is not None and agent.episodic is not None
    assert agent.trace_path.parent == traces
    assert agent.trace_path.name.startswith("web-")
    context = agent.build_context("what did you find in dialogue.xlsx?")
    assert context.text.count("INTAKE") >= 1
    assert "playbook" in context.summary() or "intake" in context.text.lower()
    assert "dialogue.xlsx" in context.text                 # recalled
