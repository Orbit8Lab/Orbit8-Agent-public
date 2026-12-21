"""#100: requests nothing can do correctly are recorded, not dropped or
replaced by a near-miss."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from orbit8 import unmet
from orbit8.controller import Job
from orbit8.orchestrator import SYSTEM, ChatOrchestrator
from orbit8.schemas import IntakeBrief
from orbit8.skill_docs import SkillLibrary, default_skills_dir

from test_classifier_lqa_scope import Classifier


@pytest.fixture()
def job(tmp_path: Path) -> Job:
    src = tmp_path / "s.json"
    src.write_text(json.dumps({"A": "开始"}, ensure_ascii=False), encoding="utf-8")
    return Job.init(tmp_path / "jobs", "unmet-job", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["en"]),
        source_files=[str(src)])


def test_record_list_and_summary(tmp_path):
    a, b = tmp_path / "jobs" / "a", tmp_path / "jobs" / "b"
    unmet.record(a, request="word count by speaker", kind="new_output",
                 stage="LQA", by="eva")
    unmet.record(b, request="run LQA only on dialogue", kind="variant",
                 closest="rerun_lqa", needed="a type filter on rerun_lqa")
    (b / unmet.FILENAME).open("a").write('{"torn')          # a torn write
    assert [e["request"] for e in unmet.list_job(b)] == ["run LQA only on dialogue"]
    every = unmet.list_all(tmp_path / "jobs")
    assert {e["job_id"] for e in every} == {"a", "b"}
    assert unmet.summary(every)["by_kind"] == {"new_output": 1, "variant": 1}
    assert [e["kind"] for e in unmet.list_all(tmp_path / "jobs", kind="variant")] == ["variant"]
    with pytest.raises(unmet.UnmetError):
        unmet.record(a, request="x", kind="whatever")
    with pytest.raises(unmet.UnmetError):
        unmet.record(a, request="  ", kind="variant")


def test_the_chat_can_record_and_is_told_not_to_substitute(job):
    assert "record_unmet" in ChatOrchestrator.tool_names()
    assert "do NOT run the close thing as if it were the request" in SYSTEM
    agent = ChatOrchestrator(job, Classifier(), operator="eva")
    out = agent._tools()["record_unmet"]({
        "request": "deliver in our layout", "kind": "new_output",
        "closest": "deliver_po", "needed": "a client-layout writer"})
    assert out.startswith("recorded (new_output)")
    [entry] = unmet.list_job(job.store.job_dir)
    assert entry["by"] == "eva" and entry["job_id"] == "unmet-job"
    assert entry["stage"]                                    # the job's stage
    assert agent._tools()["record_unmet"]({"request": "x", "kind": "?"}).startswith("error:")


def test_the_diagnose_skill_loads_and_is_indexed():
    lib = SkillLibrary.load(default_skills_dir(),
                            known_tools=set(ChatOrchestrator.tool_names()))
    names = [s.name for s in lib.for_request("能不能导出成TMX格式？")]
    assert "diagnose-request" in names
    assert any(line.startswith("- diagnose-request") for line in lib.index())


def test_api_job_and_lead_views(tmp_path, job, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server import unmet_api
    from orbit8.server.app import create_app
    monkeypatch.delenv("ORBIT8_PE_LEADS", raising=False)
    unmet.record(job.store.job_dir, request="TMX export", kind="new_output")
    client = TestClient(create_app(jobs_root=tmp_path / "jobs"))
    got = client.get(f"/jobs/{job.store.job_id}/unmet").json()
    assert got["total"] == 1 and got["entries"][0]["request"] == "TMX export"
    assert client.get("/unmet").json()["by_kind"] == {"new_output": 1}
    monkeypatch.setattr(unmet_api, "is_lead", lambda user: False)
    assert client.get("/unmet").status_code == 403


def test_cli_lists(tmp_path, capsys):
    from orbit8.cli import main
    unmet.record(tmp_path / "j1", request="word count by speaker",
                 kind="new_output", needed="a report task")
    assert main(["unmet", "--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "1 unmet request(s); by kind: new_output 1" in out
    assert "needed: a report task" in out
