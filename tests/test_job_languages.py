"""A job's languages: standard codes, and changing them before work
depends on them (#106 follow-up). One action behind the web and chat."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from orbit8 import actions, job_languages
from orbit8.actions import ActionContext, ActionError
from orbit8.controller import Job
from orbit8.orchestrator import ChatOrchestrator
from orbit8.schemas import IntakeBrief, SourceBatch, SourceString


def _job(tmp_path: Path, targets=("cn",), source="en") -> Job:
    src = tmp_path / "s.json"
    src.write_text(json.dumps({"K": "Hello"}), encoding="utf-8")
    return Job.init(tmp_path / "jobs", "lang", intake=IntakeBrief(
        game="G", source_lang=source, target_locales=list(targets)),
        source_files=[str(src)])


def test_standardize():
    assert job_languages.standardize("cn") == "zh-CN"
    assert job_languages.standardize(" jp ") == "ja"
    assert job_languages.standardize("en-US") == "en-US"
    source, targets, notes = job_languages.standardize_all("en", ["cn", "zh-CN", "ko"])
    assert (source, targets) == ("en", ["zh-CN", "ko"])
    assert notes == ["'cn' is not a language code; standardized to 'zh-CN'"]


def test_standardize_a_job_with_no_arguments(tmp_path):
    job = _job(tmp_path)
    job._run_db("cn")                                   # left by a page view
    assert job.store.run_db_path("cn").exists()
    assert job_languages.nonstandard(job) == ["'cn' should be 'zh-CN'"]
    text = actions.describe("set_languages", job, {})
    assert text == ("Change this job's languages: targets cn -> zh-CN. "
                    "Nothing else about the job changes.")
    result = actions.run("set_languages", job, {}, ActionContext(by="eva"))
    assert result["target_locales"] == ["zh-CN"]
    assert job._intake().target_locales == ["zh-CN"]
    assert not job.store.run_db_path("cn").exists()     # empty store removed
    assert job.control["language_changes"][0]["by"] == "eva"
    assert job_languages.nonstandard(job) == []
    again = actions.run("set_languages", job, {}, ActionContext(by="eva"))
    assert again["status"] == "unchanged"


def test_add_a_target_and_refusals(tmp_path):
    job = _job(tmp_path, targets=("zh-CN",))
    done = actions.run("set_languages", job, {"target_locales": ["zh-CN", "fr"]},
                       ActionContext())
    assert done["target_locales"] == ["zh-CN", "fr"]
    with pytest.raises(ActionError) as err:
        actions.run("set_languages", job, {"target_locales": ["en"]}, ActionContext())
    assert "both the source and a target" in str(err.value)
    with pytest.raises(ActionError):
        actions.run("set_languages", job, {}, ActionContext(running=True))


def test_source_fixed_after_ingest_targets_after_glossary(tmp_path):
    job = _job(tmp_path, targets=("zh-CN",))
    job.store.write(1, "strings", SourceBatch(records=[
        SourceString(key="K", text="Hello", file_ref="s.json")]), produced_by="test")
    with pytest.raises(ActionError) as err:
        actions.describe("set_languages", job, {"source_lang": "de"})
    assert "only change before ingest" in str(err.value)
    assert actions.run("set_languages", job, {"target_locales": ["zh-CN", "ja"]},
                       ActionContext())["status"] == "done"
    (job.store.job_dir / "s3").mkdir()
    with pytest.raises(ActionError) as err:
        actions.run("set_languages", job, {"target_locales": ["zh-CN"]}, ActionContext())
    assert "can no longer change" in str(err.value)


def test_the_chat_is_told_about_nonstandard_codes(tmp_path):
    job = _job(tmp_path)
    facts = ChatOrchestrator(job, provider=None, operator="t")._job_facts()
    assert "'cn' should be 'zh-CN' (set_languages can standardize them)" in facts


def test_api_route(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    job = _job(tmp_path)
    root = tmp_path / "jobs"
    client = TestClient(create_app(jobs_root=root, runner=JobRunner(root, dry_run=True)))
    r = client.put(f"/jobs/{job.job_id}/languages", json={})
    assert r.status_code == 200, r.text
    assert r.json()["target_locales"] == ["zh-CN"]
    bad = client.put(f"/jobs/{job.job_id}/languages", json={"target_locales": ["en"]})
    assert bad.status_code == 409
