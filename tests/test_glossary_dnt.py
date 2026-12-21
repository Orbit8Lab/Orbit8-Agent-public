"""#143: do-not-translate and forbidden terms from a client's glossary.

A status column decides single rows; a whole file can be a list of names
kept as written (one column is enough) or of renderings that must never
appear. Both reach the translator's brief, freeze at G1, and are enforced
by the deterministic gate."""
from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient          # noqa: E402

from orbit8 import references as rf  # noqa: E402
from orbit8.gate_checks import GateConfig, run_gate  # noqa: E402
from orbit8.glossary import Glossary, render_brief  # noqa: E402
from orbit8.schemas import BugType  # noqa: E402
from test_references import _job, _job_obj, _staged, _upload, _walk  # noqa: E402

# The test job is zh → en; its source has 开始游戏, 退出, 传说之剑.
STATUS_CSV = ("原文,译文,状态\n"
              "传说之剑,Legendary Sword,approved\n"
              "Orbit8,,不翻译\n"
              "传说之剑,Sword of Legend,禁用\n"
              "退出,Quit,\n").encode()


@pytest.fixture
def client(tmp_path) -> TestClient:
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    jobs = tmp_path / "jobs"
    return TestClient(create_app(jobs_root=jobs,
                                 runner=JobRunner(jobs, dry_run=True)))


def _file(response, name):
    return next(f for f in response.json()["files"] if f["file"] == name)


def _payload(job, locale="en") -> dict:
    path = job.store.stage_dir(3) / f"t1.{locale}.staged.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("cell, status", [
    ("禁用", "forbidden"), ("Do not use", "forbidden"), ("deprecated", "forbidden"),
    ("DNT", "dnt"), ("不翻译", "dnt"), ("Keep as is", "dnt"),
    ("preferred", "preferred"), ("Approved", "locked"), ("已确认", "locked"),
    ("", None), ("maybe", None),
])
def test_status_cells_clients_write(cell, status):
    assert rf.row_status(cell) == status


def test_a_status_column_is_found_and_decides_each_row(client):
    jid = _job(client)
    r = _upload(client, jid, "terms.csv", STATUS_CSV, kind="glossary")
    info = _file(r, "terms.csv")
    assert info["status"] == "ok" and info["dnt"] == 1 and info["forbidden"] == 1
    job = _job_obj(client, jid)
    _walk(job, "G1")
    staged = _payload(job)
    assert staged["terms"]["传说之剑"]["translation"] == "Legendary Sword"
    assert staged["terms"]["Orbit8"] == {**staged["terms"]["Orbit8"],
                                         "translation": "Orbit8", "dnt": True,
                                         "locked": True}
    assert staged["forbidden"] == [{"term": "传说之剑",
                                    "text": "Sword of Legend",
                                    "file": "terms.csv"}]


def test_a_one_column_name_list_kept_as_written(client):
    jid = _job(client)
    r = _upload(client, jid, "names.csv", "Name\nOrbit8\nSteam\n".encode(),
                kind="glossary")
    assert _file(r, "names.csv").get("blocks_g1") is True
    r = client.put(f"/jobs/{jid}/references/glossary",
                   json={"file": "names.csv", "trust": "dnt"})
    info = _file(r, "names.csv")
    assert info["trust"] == "dnt" and info["dnt"] == 2
    assert not info.get("blocks_g1")
    job = _job_obj(client, jid)
    _walk(job, "G1")
    terms = _staged(job)
    assert terms["Steam"]["translation"] == "Steam" and terms["Steam"]["dnt"]
    assert client.post(f"/jobs/{jid}/approve",
                       json={"gate": "G1", "by": "lead"}).status_code == 200


def test_a_banned_word_list_in_the_target_language(client):
    jid = _job(client)
    _upload(client, jid, "banned.csv", "Word\nBoss\nNoob\n".encode(),
            kind="glossary")
    r = client.put(f"/jobs/{jid}/references/glossary",
                   json={"file": "banned.csv", "trust": "forbidden"})
    info = _file(r, "banned.csv")
    assert info["forbidden"] == 2 and not info.get("blocks_g1")
    job = _job_obj(client, jid)
    _walk(job, "G1")
    assert {f["text"] for f in _payload(job)["forbidden"]} == {"Boss", "Noob"}
    assert all(f.get("term") is None for f in _payload(job)["forbidden"])


def test_forbidden_renderings_freeze_at_g1_and_reach_the_gate(client):
    jid = _job(client)
    _upload(client, jid, "terms.csv", STATUS_CSV, kind="glossary")
    job = _job_obj(client, jid)
    _walk(job, "G1")
    assert client.post(f"/jobs/{jid}/approve",
                       json={"gate": "G1", "by": "lead"}).status_code == 200
    glossary = job._glossary("en")
    fields = glossary.gate_terms()
    assert fields["forbidden"] == [("传说之剑", "Sword of Legend")]
    assert fields["dnt"] == ["Orbit8"]
    assert fields["locked_terms"]["Orbit8"] == "Orbit8"
    # a later glossary version keeps them
    job.apply_glossary_edits("en", [{"term": "退出", "status": "approved",
                                     "target": "Exit"}], by="lead",
                             session_id="s1")
    assert job._glossary("en").gate_terms()["forbidden"] == fields["forbidden"]


def test_the_gate_flags_a_forbidden_rendering_only_where_it_applies():
    cfg = GateConfig(source_lang="zh", target_lang="en",
                     forbidden=[("传说之剑", "Sword of Legend"), (None, "Noob")])
    found = run_gate("k", "传说之剑在发光。", "The Sword of Legend glows.", cfg)
    assert [f.bug_type for f in found] == [BugType.TERMINOLOGY]
    assert "forbids for '传说之剑'" in found[0].message
    # the term is not in this source: its forbidden rendering is not checked
    assert run_gate("k", "剑在发光。", "The Sword of Legend glows.", cfg) == []
    # a word banned everywhere
    found = run_gate("k", "你这个菜鸟。", "You noob.", cfg)
    assert [f.message for f in found] == ["Uses 'Noob', which the client "
                                          "glossary forbids."]


def test_the_translator_is_told_what_to_keep_and_what_never_to_use():
    glossary = Glossary.from_layers("G", "en", t1={
        "terms": {"Orbit8": {"translation": "Orbit8", "locked": True,
                             "dnt": True},
                  "传说之剑": {"translation": "Legendary Sword",
                               "locked": True}},
        "forbidden": [{"term": "传说之剑", "text": "Sword of Legend"},
                      {"text": "Noob", "note": "rude"},
                      {"term": "退出", "text": "Leave"}]})
    brief = glossary.brief_for(["Orbit8 出品：传说之剑"])
    text = render_brief(brief)
    assert '"Orbit8" — DO NOT TRANSLATE: keep it exactly as written' in text
    assert '"Sword of Legend" for "传说之剑"' in text
    assert '"Noob" anywhere — rude' in text
    assert "Leave" not in text            # 退出 is not in this batch
