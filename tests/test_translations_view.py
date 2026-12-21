"""Read-only translations: a job's glossary terms (any version) and its
strings with their translations, filtered and paged (translations_view.py).
Nothing is created or changed by reading them."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from orbit8.controller import Job  # noqa: E402

SOURCE = {
    "UI_START": "开始游戏",
    "TIP_FROST": "霜晶点会扩散。",
    "DLG_WOLF": "狼人在黑夜中睁开了眼睛。",
    "DLG_MOON": "血月升起时，狼人会出现。",
}
GLOSSARY = {
    "霜晶点": {"translation": "Frost Node", "type": "other", "locked": True,
               "source": "client glossary terms.xlsx"},
    "狼人": {"translation": "Werewolf", "type": "role", "locked": True},
    "地图": {"translation": "Map", "type": "ui", "locked": False},
}


def _walk(job: Job, until: str, *, max_steps: int = 200) -> None:
    for gate, by in [("G0", "pm"), ("SA", "lead"), ("G1", "dev"),
                     ("G2", "client"), ("G3", None)]:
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


@pytest.fixture()
def client_job(tmp_path: Path):
    from fastapi.testclient import TestClient

    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    jobs = tmp_path / "jobs"
    client = TestClient(create_app(jobs_root=jobs,
                                   runner=JobRunner(jobs, dry_run=True)))
    r = client.post("/jobs", files={"file": ("s.json", io.BytesIO(
        json.dumps(SOURCE, ensure_ascii=False).encode()))},
        data={"game": "G", "source_lang": "zh", "target_locales": "en",
              "autostart": "false"})
    job = Job(client.app.state.jobs_root, r.json()["job_id"])
    return client, job


def _translated(client, job):
    _walk(job, "G1")
    (job.store.stage_dir(3) / "t1.en.staged.json").write_text(
        json.dumps({"terms": GLOSSARY}, ensure_ascii=False), encoding="utf-8")
    job.approve("G1", by="dev")
    _walk(job, "G3")
    rows = job._run_db("en")
    by_key = {r["keys"][0]: r for r in rows.all_segments()}
    # One string follows the glossary, one breaks it, one post-edited.
    rows.record(by_key["TIP_FROST"]["uid"], status="accepted",
                target="The Frost Node spreads.", resolution="post-edited")
    rows.record(by_key["DLG_WOLF"]["uid"], status="flagged",
                target="The wolfman opened his eyes in the night.")
    return by_key


def _get(client, job, path, expect=200, **params):
    r = client.get(f"/jobs/{job.job_id}{path}", params=params)
    assert r.status_code == expect, r.text
    return r.json()


# ------------------------------------------------------------ glossary

def test_the_glossary_in_use_lists_every_term(client_job):
    client, job = client_job
    _translated(client, job)
    out = _get(client, job, "/glossary/terms", locale="en")
    assert (out["which"], out["in_use"], out["count"]) == ("v1", True, 3)
    rows = {t["term"]: t for t in out["terms"]}
    assert rows["霜晶点"] == {
        "term": "霜晶点", "translation": "Frost Node", "type": "other",
        "locked": True, "source": "client glossary terms.xlsx", "notes": None,
        "context": None, "open_flags": 0}
    assert rows["地图"]["locked"] is False
    assert _get(client, job, "/glossary/terms", locale="en",
                version=1)["which"] == "v1"
    _get(client, job, "/glossary/terms", expect=404, locale="en", version=7)
    _get(client, job, "/glossary/terms", expect=400, locale="xx")


def test_before_g1_the_staged_glossary_is_shown(client_job):
    client, job = client_job
    _get(client, job, "/glossary/terms", expect=404, locale="en")
    _walk(job, "G1")
    (job.store.stage_dir(3) / "t1.en.staged.json").write_text(
        json.dumps({"terms": GLOSSARY}, ensure_ascii=False), encoding="utf-8")
    out = _get(client, job, "/glossary/terms", locale="en")
    assert (out["which"], out["newest"], out["count"]) == ("staged", 0, 3)


# ------------------------------------------------------------- strings

def test_strings_show_translation_origin_findings_and_breaches(client_job):
    client, job = client_job
    by_key = _translated(client, job)
    out = _get(client, job, "/strings", locale="en")
    assert (out["total"], out["all"], out["glossary"]) == (4, 4, True)
    rows = {r["keys"][0]: r for r in out["items"]}
    assert [r["keys"][0] for r in out["items"]] == list(SOURCE)  # file order
    frost = rows["TIP_FROST"]
    assert (frost["target"], frost["resolution"], frost["prior"]) == (
        "The Frost Node spreads.", "post-edited", "confirmed")
    assert frost["breaches"] == {}
    assert rows["DLG_WOLF"]["breaches"] == {"狼人": "Werewolf"}
    assert out["breaking"] >= 1
    assert out["counts"]["status"]["accepted"] >= 1
    assert out["counts"]["resolution"]["post-edited"] == 1
    assert by_key["UI_START"]["uid"] == rows["UI_START"]["uid"]


def test_strings_filter_search_and_page(client_job):
    client, job = client_job
    _translated(client, job)

    def keys(**params):
        return [r["keys"][0] for r in _get(client, job, "/strings",
                                           locale="en", **params)["items"]]
    assert keys(term="狼人") == ["DLG_WOLF", "DLG_MOON"]
    assert "DLG_WOLF" in keys(breaks_glossary="true")
    assert "TIP_FROST" not in keys(breaks_glossary="true")
    assert keys(resolution="post-edited") == ["TIP_FROST"]
    flagged = keys(status="flagged")
    assert "DLG_WOLF" in flagged and "TIP_FROST" not in flagged
    assert keys(q="wolfman") == ["DLG_WOLF"]           # in the translation
    assert keys(q="tip_frost") == ["TIP_FROST"]       # in the key
    assert keys(q="血月") == ["DLG_MOON"]               # in the source
    page = _get(client, job, "/strings", locale="en", offset=1, limit=2)
    assert (page["total"], len(page["items"]), page["offset"]) == (4, 2, 1)
    _get(client, job, "/strings", expect=400, locale="xx")


def test_nothing_translated_yet_says_so(client_job):
    client, job = client_job
    assert "nothing translated" in _get(client, job, "/strings", expect=404,
                                        locale="en")["detail"]


def _fingerprint(root: Path) -> dict:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_reading_changes_nothing(client_job):
    client, job = client_job
    _translated(client, job)
    root = job.store.job_dir
    before = _fingerprint(root)
    sessions = client.get(f"/jobs/{job.job_id}/pe/sessions").json()
    _get(client, job, "/glossary/terms", locale="en")
    _get(client, job, "/glossary/terms", locale="en", version=1)
    _get(client, job, "/strings", locale="en", breaks_glossary="true")
    assert _fingerprint(root) == before
    assert client.get(f"/jobs/{job.job_id}/pe/sessions").json() == sessions


def test_contractors_cannot_read_the_whole_job():
    from orbit8.server.app import CONTRACTOR_ROUTES
    assert not any(path in ("/jobs/{job_id}/strings",
                            "/jobs/{job_id}/glossary/terms")
                   for _m, path in CONTRACTOR_ROUTES)
