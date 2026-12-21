"""Translations a source file already holds (#64): reported on the Sources
page, and either reviewed (they become the job's translations, the AI
fills only the gaps, LQA checks all) or ignored (everything fresh)."""
from __future__ import annotations

from pathlib import Path

import pytest

from orbit8 import actions
from orbit8 import existing_translations as et
from orbit8.actions import ActionContext, ActionError
from orbit8.controller import Job
from orbit8.orchestrator import ChatOrchestrator
from orbit8.schemas import IntakeBrief

from test_pe_write_back import _walk

PO = '''msgid ""
msgstr ""
"Content-Type: text/plain; charset=UTF-8\\n"
"Language: zh_CN\\n"

#: data/world/critters/badger.lua:7
msgid "Badger"
msgstr "獾"

#: data/world/critters/bunny.lua:7
msgid "Bunny"
msgstr "兔子"

#: data/ui/menu.lua:3
#, fuzzy
msgid "Quit game"
msgstr "退出"

#: data/ui/menu.lua:4
msgid "Save game"
msgstr ""
'''


def _job(tmp_path: Path, targets=("zh-CN",)) -> Job:
    src = tmp_path / "zh_CN.po"
    src.write_text(PO, encoding="utf-8")
    return Job.init(tmp_path / "jobs", "held", intake=IntakeBrief(
        game="G", source_lang="en", target_locales=list(targets)),
        source_files=[str(src)], pilot_size=2)


def test_detect(tmp_path):
    job = _job(tmp_path)
    found = et.detect(Path(job.control["source_files"][0]))
    assert found == {"locale": "zh-CN", "count": 2, "fuzzy": 1, "of": 4}


def test_choice_is_checked(tmp_path):
    job = _job(tmp_path, targets=("fr",))
    with pytest.raises(ActionError) as err:
        actions.describe("use_existing_translations", job, {"use": "review"})
    assert "zh-CN is not a target language" in str(err.value)
    with pytest.raises(ActionError):
        actions.describe("use_existing_translations", job, {"use": "maybe"})
    # ignoring them needs no target language
    done = actions.run("use_existing_translations", job, {"use": "ignore"}, ActionContext())
    assert (done["use"], done["locale"]) == ("ignore", "zh-CN")


def test_review_imports_them_and_translates_only_the_rest(tmp_path):
    job = _job(tmp_path)
    text = actions.describe("use_existing_translations", job, {"use": "review"})
    assert text.startswith("Use the 2 translations")
    actions.run("use_existing_translations", job, {"use": "review"},
                ActionContext(by="eva"))
    assert et.choice(job) == {"use": "review", "locale": "zh-CN", "by": "eva"}
    _walk(job, "G3")
    rows = {r["text"]: r for r in job._run_db("zh-CN").all_segments()}
    assert (rows["Badger"]["target"], rows["Badger"]["resolution"]) == ("獾", "existing")
    assert rows["Bunny"]["target"] == "兔子"
    # empty and fuzzy entries were translated, not imported
    assert rows["Save game"]["resolution"] != "existing"
    assert rows["Quit game"]["resolution"] != "existing"
    assert rows["Quit game"]["target"] != "退出"
    # the choice is fixed once translation into that language started
    with pytest.raises(ActionError) as err:
        actions.run("use_existing_translations", job, {"use": "ignore"}, ActionContext())
    assert "has started" in str(err.value)


def test_ignore_translates_everything(tmp_path):
    job = _job(tmp_path)
    actions.run("use_existing_translations", job, {"use": "ignore"}, ActionContext())
    _walk(job, "G3")
    rows = job._run_db("zh-CN").all_segments()
    assert not any(r["resolution"] == "existing" for r in rows)


def test_chat_is_told(tmp_path):
    job = _job(tmp_path)
    facts = ChatOrchestrator(job, provider=None, operator="t")._job_facts()
    assert "zh_CN.po 2/4 in zh-CN" in facts
    assert "use_existing_translations" in facts


def test_sources_page_and_route(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    job = _job(tmp_path)
    root = tmp_path / "jobs"
    client = TestClient(create_app(jobs_root=root, runner=JobRunner(root, dry_run=True)))
    page = client.get(f"/jobs/{job.job_id}/sources").json()
    assert page["files"][0]["existing"]["count"] == 2
    assert page["existing_translations"] is None
    chosen = client.put(f"/jobs/{job.job_id}/sources/existing", json={"use": "review"})
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["existing_translations"]["locale"] == "zh-CN"
