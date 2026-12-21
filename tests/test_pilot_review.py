"""G2 reviews the pilot's strings, not a counts file: the pilot picks
strings of every type, records which, and they come back with their
outcome, checker notes and glossary terms, on the page and as a workbook."""
from __future__ import annotations

import io

import pytest

from orbit8 import pilot_review
from orbit8.graphs.translate import pilot_sample
from orbit8.schemas import Domain, SegmentRef, TranslateRunSummary

from test_drop_apply import _job, advance


def _refs(**sizes):
    out = []
    for domain, n in sizes.items():
        out += [SegmentRef(uid=f"{domain}{i}", domain=Domain(domain), seq=i)
                for i in range(n)]
    return out


def test_the_pilot_samples_every_type_not_the_first_strings():
    refs = _refs(ui=200, dialogue=60, item_desc=30, system=10)
    chosen = pilot_sample(refs, 30)
    assert len(chosen) == 30
    by_type = {}
    for ref in chosen:
        by_type.setdefault(ref.domain.value, []).append(ref.uid)
    assert set(by_type) == {"ui", "dialogue", "item_desc", "system"}
    assert len(by_type["ui"]) > len(by_type["dialogue"]) > len(by_type["system"])
    # dialogue comes as consecutive lines of a scene
    assert by_type["dialogue"] == [f"dialogue{i}"
                                   for i in range(len(by_type["dialogue"]))]


def test_a_small_job_or_a_rare_type_is_taken_whole():
    refs = _refs(ui=5, map=1)
    assert pilot_sample(refs, 30) == refs
    chosen = pilot_sample(_refs(ui=100, map=1), 10)
    assert "map0" in {r.uid for r in chosen} and len(chosen) == 10


def test_more_types_than_room_still_fills_exactly():
    refs = _refs(ui=3, dialogue=3, map=3, item_desc=3, system=3, marketing=3)
    assert len(pilot_sample(refs, 4)) == 4


@pytest.fixture
def job(tmp_path):
    job = _job(tmp_path)
    stop, _ = advance(job, approve=("G0", "SA", "G1"))
    assert stop == "G2"
    return job


def test_g2_shows_the_pilot_strings(job):
    data = pilot_review.review(job)
    assert [loc["locale"] for loc in data["locales"]] == ["en", "ja"]
    assert data["waiting"] == []
    en = data["locales"][0]
    assert en["sample_recorded"] is True
    assert en["strings"] == 5
    by_key = {row["key"]: row for row in en["rows"]}
    assert by_key["MENU_QUIT"]["source"] == "退出"
    assert by_key["MENU_QUIT"]["translation"]
    assert all(row["outcome"] for row in en["rows"])
    assert sum(en["types"].values()) == 5


def test_strings_filled_from_the_clients_files_are_not_the_pilots(job):
    run_db = job._run_db("en")
    summary = job.store.read(4, "run_summary.pilot.en", TranslateRunSummary)
    uid = summary.sample[0]
    # a pilot run before its sample was recorded is found by outcome
    job.store.write(4, "run_summary.pilot.en",
                    summary.model_copy(update={"sample": []}),
                    produced_by="test")
    run_db.record(uid, status="accepted", target="Quit",
                  resolution="existing")
    en = pilot_review.locale_review(job, "en")
    assert en["sample_recorded"] is False
    assert uid not in {row["uid"] for row in en["rows"]}
    assert en["strings"] == 4


def test_the_review_workbook(job):
    from openpyxl import load_workbook
    book = load_workbook(io.BytesIO(pilot_review.workbook(job)))
    assert book.sheetnames == ["Summary", "Pilot en", "Pilot ja"]
    rows = list(book["Pilot en"].iter_rows(values_only=True))
    assert rows[0] == pilot_review.HEADERS
    assert len(rows) == 6
    assert {r[2] for r in rows[1:]} >= {"退出", "开始游戏"}
    assert all(r[7] is None for r in rows[1:])        # Verdict left to fill
    summary = list(book["Summary"].iter_rows(values_only=True))
    assert summary[1][:2] == ("en", 5)


def test_no_pilot_yet(tmp_path):
    job = _job(tmp_path)
    advance(job, approve=("G0", "SA"))
    assert pilot_review.review(job) == {"locales": [],
                                        "waiting": ["en", "ja"]}


def test_the_routes(job, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.delenv("ORBIT8_BASIC_AUTH", raising=False)
    root = job.store.root
    client = TestClient(create_app(jobs_root=root,
                                   runner=JobRunner(root, dry_run=True)))
    r = client.get(f"/jobs/{job.job_id}/pilot")
    assert r.status_code == 200, r.text
    assert r.json()["locales"][0]["strings"] == 5
    sheet = client.get(f"/jobs/{job.job_id}/pilot/export")
    assert sheet.status_code == 200
    assert "pilot-review.xlsx" in sheet.headers["content-disposition"]


def test_a_real_pilot_saves_the_workbook_with_the_job(job):
    path = pilot_review.write(job)
    assert path is not None and path.name == pilot_review.PILOT_FILE
    assert path.stat().st_size > 0
