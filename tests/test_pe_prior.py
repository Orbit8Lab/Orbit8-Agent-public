"""Earlier work in post-editing (#175) and selection actions (#176).

Done when: every segment says where its translation came from before the
session (a locked TM file, a person's earlier confirmation, a TM, the
source file's own translations, an earlier job's glossary), the list and
batch confirm filter by it, sessions created before it are filled in on
their next listing, glossary terms can be removed in bulk, and a
selection becomes one dev query to the client.
"""
from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path

import pytest

from orbit8 import glossary_table as gt
from orbit8 import source_issues as si
from orbit8.memory import RunDB
from orbit8.pe import source as pe_source
from orbit8.pe.store import Invalid, PEStore, default_db_path as default_pe_db
from orbit8.schemas import GlossaryDelta, UniqueString

from test_pe_team import TEXTS, USERS

#: uid → (status, resolution) — the rest are machine translations.
EARLIER = {
    "u0000": ("accepted", "tm_locked"),
    "u0001": ("accepted", "tm_reuse"),
    "u0002": ("accepted", "existing"),
    "u0003": ("accepted", "post-edited"),
    "u0004": ("accepted", "reuse"),
    "u0005": ("mtpe", "tm_post_edit"),
}

TERMS = {
    "Dragon": {"translation": "龙", "type": "creature", "locked": True,
               "source": "client glossary terms.xlsx"},
    "Mana": {"translation": "法力", "type": "item", "locked": False,
             "source": "client glossary extras.xlsx"},
    "Sword": {"translation": "剑", "type": "item", "locked": True,
              "source": "glossary memory job-1 v2"},
    "Door": {"translation": "门", "type": "item", "locked": True},
    "Quest": {"translation": "任务", "type": "other"},
}


def _seed(job_dir: Path) -> None:
    (job_dir / "runs").mkdir(parents=True, exist_ok=True)
    db = RunDB(job_dir / "runs" / "zh.db")
    db.seed([UniqueString(uid=f"u{i:04d}", text=t, keys=[f"K{i}"])
             for i, t in enumerate(TEXTS)])
    for i, t in enumerate(TEXTS):
        status, resolution = EARLIER.get(f"u{i:04d}",
                                         ("mtpe", "low_confidence"))
        db.record(f"u{i:04d}", status=status, target=f"zh:{t}",
                  resolution=resolution)
    db.conn.close()
    refs = job_dir / "references"
    refs.mkdir(exist_ok=True)
    (refs / "tm-applied.zh.json").write_text(json.dumps({
        "u0000": {"file": "release1.po", "level": "locked", "match": "key",
                  "applied": True},
        "u0001": {"file": "vendor.xlsx", "level": "reuse",
                  "match": "normalized", "applied": True}}))
    s3 = job_dir / "s3"
    s3.mkdir(exist_ok=True)
    (s3 / "glossary.v1.zh.json").write_text(json.dumps(
        {"payload": {"terms": TERMS}}, ensure_ascii=False))


@pytest.fixture()
def job_dir(tmp_path):
    path = tmp_path / "jobs" / "j1"
    _seed(path)
    return path


@pytest.fixture()
def store(tmp_path):
    return PEStore(tmp_path / "pe" / "pe.db")


def _session(store, job_dir, kind="sentence"):
    if kind == "glossary":
        segs, which = pe_source.glossary_segments(job_dir, "zh")
    else:
        segs, which = pe_source.job_segments(job_dir, "zh", "all"), "all"
    return store.create_session(tenant_id="default", job_id="j1", locale="zh",
                                source_lang="en", scope=which, segments=segs,
                                by="lead", kind=kind)["id"]


def _by_uid(store, sid, **kw):
    return {s["uid"]: s for s in store.segments(
        sid, order="file", limit=500, **kw)["items"]}


# ---------------------------------------------------------------- tagging

def test_each_string_says_where_its_translation_came_from(job_dir):
    segs = {s["uid"]: s for s in pe_source.job_segments(job_dir, "zh", "all")}
    assert {u: segs[u]["prior"] for u in segs} == {
        "u0000": "locked", "u0001": "tm", "u0002": "previous",
        "u0003": "confirmed", "u0004": "tm", "u0005": "tm",
        **{f"u{i:04d}": "" for i in range(6, 10)}}
    assert segs["u0000"]["prior_detail"] == "release1.po (locked TM, same key)"
    assert "vendor.xlsx" in segs["u0001"]["prior_detail"]
    assert segs["u0003"]["prior_detail"] == "confirmed in post-editing"
    assert segs["u0009"]["prior_detail"] is None


def test_each_term_says_where_it_came_from(job_dir):
    segs, which = pe_source.glossary_segments(job_dir, "zh")
    got = {s["uid"]: (s["prior"], s["prior_detail"]) for s in segs}
    assert which == "v1"
    assert got == {
        "term:Dragon": ("locked", "client glossary terms.xlsx"),
        "term:Mana": ("tm", "client glossary extras.xlsx (preferred)"),
        "term:Sword": ("memory", "approved in job-1 v2"),
        "term:Door": ("confirmed", "locked in glossary v1"),
        "term:Quest": ("", None),
    }


def test_the_glossary_review_table_shows_earlier_terms():
    rows = {r.term: r.earlier for r in gt.build_review_rows(
        GlossaryDelta(), {"zh": TERMS}, ["zh"])}
    assert rows["Dragon"] == "Locked earlier — client glossary terms.xlsx"
    assert rows["Sword"] == "Earlier job — approved in job-1 v2"
    # approved in this review is what the Decision column says
    assert rows["Door"] == "" and rows["Quest"] == ""
    assert "Earlier" in gt.review_headers(["zh"])


# ------------------------------------------------------- filter and counts

def test_filter_count_and_batch_confirm_by_prior(store, job_dir):
    sid = _session(store, job_dir)
    page = store.segments(sid, priors=["locked", "confirmed"], limit=500)
    assert {s["uid"] for s in page["items"]} == {"u0000", "u0003"}
    assert page["priors"] == {"locked": 1, "confirmed": 1, "tm": 3,
                              "previous": 1}
    assert len(store.segments(sid, priors=["none"])["items"]) == 4
    with pytest.raises(Invalid):
        store.segments(sid, priors=["guessed"])

    rows = store.matching(sid, priors=["locked", "tm"])
    items = [{"id": r["id"], "version": r["version"]} for r in rows]
    done = store.bulk_confirm(sid, items, by="lead", dry_run=False)
    assert done["confirmed"] == 4
    statuses = {u: s["status"] for u, s in _by_uid(store, sid).items()}
    assert [u for u, st in sorted(statuses.items())
            if st == "confirmed"] == ["u0000", "u0001", "u0004", "u0005"]


def test_an_older_session_is_filled_in(store, job_dir):
    sid = _session(store, job_dir)
    conn = sqlite3.connect(store.path)
    conn.execute("UPDATE segments SET prior = NULL, prior_detail = NULL")
    conn.commit()
    conn.close()
    assert store.needs_priors(sid)
    assert store.fill_priors(sid, pe_source.priors(job_dir, "zh",
                                                   "sentence")) == 10
    assert not store.needs_priors(sid)
    got = _by_uid(store, sid)
    assert got["u0000"]["prior"] == "locked"
    assert got["u0009"]["prior"] == ""
    assert "release1.po" in got["u0000"]["prior_detail"]


# ---------------------------------------------------------- bulk remove

def test_terms_are_removed_in_bulk_sentences_never(store, job_dir):
    gid = _session(store, job_dir, "glossary")
    rows = store.matching(gid, priors=["tm", "none"])
    items = [{"id": r["id"], "version": r["version"]} for r in rows]
    preview = store.bulk_confirm(gid, items, by="lead", action="remove")
    assert preview["action"] == "remove" and preview["confirmed"] == 2
    store.bulk_confirm(gid, items, by="lead", action="remove", dry_run=False)
    got = _by_uid(store, gid)
    assert got["term:Mana"]["status"] == got["term:Quest"]["status"] == \
        "removed"
    assert got["term:Dragon"]["status"] == "untouched"
    assert any(e["kind"] == "bulk_removed" for e in store.events(gid))
    fresh = [{"id": r["id"], "version": r["version"]}
             for r in store.matching(gid, priors=["tm", "none"])]
    again = store.bulk_confirm(gid, fresh, by="lead", action="remove")
    assert again["already"] == 2

    sid = _session(store, job_dir)
    with pytest.raises(Invalid):
        store.bulk_confirm(sid, [{"id": store.matching(sid)[0]["id"]}],
                           by="lead", action="remove")
    with pytest.raises(Invalid):
        store.bulk_confirm(gid, [], by="lead", action="shred")


# ------------------------------------------------------ queries on terms

@pytest.fixture()
def seeded_strings(monkeypatch):
    strings = {f"u{i:04d}": UniqueString(uid=f"u{i:04d}", text=t,
                                         keys=[f"K{i}"])
               for i, t in enumerate(TEXTS)}
    monkeypatch.setattr(si, "_strings", lambda job: strings)
    return strings


# --------------------------------------------------------------- http

@pytest.fixture()
def api(tmp_path, monkeypatch, seeded_strings):
    from fastapi.testclient import TestClient

    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.setenv("ORBIT8_BASIC_AUTH",
                       ",".join(f"{u}:{p}" for u, p in USERS.items()))
    monkeypatch.setenv("ORBIT8_PE_LEADS", "lead")
    jobs = tmp_path / "jobs"
    client = TestClient(create_app(jobs_root=jobs,
                                   runner=JobRunner(jobs, dry_run=True)))
    auth = {"auth": ("lead", USERS["lead"])}
    r = client.post("/jobs", files={"file": ("s.json", io.BytesIO(b'{"K":"v"}'))},
                    data={"game": "G", "source_lang": "en",
                          "target_locales": "zh", "autostart": "false"}, **auth)
    jid = r.json()["job_id"]
    _seed(client.app.state.jobs_root / jid)
    return client, auth, jid


def test_http_prior_filter_backfill_remove_and_dev_query(api):
    client, auth, jid = api
    sid = client.post(f"/jobs/{jid}/pe/sessions",
                      json={"locale": "zh", "scope": "all"}, **auth).json()["id"]
    page = client.get(f"/pe/sessions/{sid}/segments?prior=locked,previous",
                      **auth).json()
    assert sorted(s["uid"] for s in page["items"]) == ["u0000", "u0002"]
    assert page["priors"]["tm"] == 3
    assert page["items"][0]["prior_detail"]

    # a session from before #175 is filled in on its next listing
    conn = sqlite3.connect(default_pe_db(client.app.state.jobs_root))
    conn.execute("UPDATE segments SET prior = NULL")
    conn.commit()
    conn.close()
    page = client.get(f"/pe/sessions/{sid}/segments?prior=locked",
                      **auth).json()
    assert [s["uid"] for s in page["items"]] == ["u0000"]

    # batch confirm by the filter
    url = f"/pe/sessions/{sid}/bulk-confirm"
    preview = client.post(url, json={"priors": ["locked", "confirmed"]},
                          **auth).json()
    assert preview["confirmed"] == 2
    assert client.post(url, json={"segment_ids": [page["items"][0]["id"]],
                                  "action": "remove"},
                       **auth).status_code == 400

    # one dev query on the selection
    chosen = [s["id"] for s in client.get(
        f"/pe/sessions/{sid}/segments?q=HP", **auth).json()["items"]]
    r = client.post(f"/pe/sessions/{sid}/source-issues", json={
        "segment_ids": chosen, "category": "ambiguous",
        "question": "HP of what?"}, **auth)
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["ref"] == "CQ-01" and out["strings"] == 3
    assert set(out["issues"]) == {"u0000", "u0002", "u0005"}
    assert client.post(f"/pe/sessions/{sid}/source-issues", json={
        "segment_ids": [], "category": "typo", "question": "?"},
        **auth).status_code == 400

    # glossary: remove in bulk, and a query on two terms
    gid = client.post(f"/jobs/{jid}/pe/sessions",
                      json={"locale": "zh", "kind": "glossary"},
                      **auth).json()["id"]
    terms = client.get(f"/pe/sessions/{gid}/segments?order=file",
                       **auth).json()["items"]
    ids = {s["uid"]: s["id"] for s in terms}
    gurl = f"/pe/sessions/{gid}/bulk-confirm"
    preview = client.post(gurl, json={"segment_ids": [ids["term:Quest"]],
                                      "action": "remove"}, **auth).json()
    done = client.post(gurl, json={"expect": preview["versions"],
                                   "action": "remove", "dry_run": False},
                       **auth).json()
    assert done["confirmed"] == 1 and done["action"] == "remove"
    r = client.post(f"/pe/sessions/{gid}/source-issues", json={
        "segment_ids": [ids["term:Door"], ids["term:Dragon"]],
        "category": "terminology", "question": "Same door?"}, **auth)
    assert r.status_code == 201, r.text
    q = next(q for q in si.load(client.app.state.load_job(jid, "default"))
             if q["ref"] == r.json()["ref"])
    assert q["term"] == "Dragon / Door" and q["terms"] == ["Dragon", "Door"]
    assert [i["source"] for i in q["instances"]] == ["Open the door."]
    assert set(r.json()["issues"]) >= {"term:Door", "term:Dragon"}


def test_priors_follow_the_job_when_stale(store, job_dir):
    """A TM or client glossary added after the session (or a reading that
    came out empty) is picked up on a later listing (#175)."""
    gid = _session(store, job_dir, "glossary")
    assert store.needs_priors(gid)                 # never read since creation
    by_uid = pe_source.priors(job_dir, "zh", "glossary")
    assert store.fill_priors(gid, by_uid) == 0     # same as at creation
    assert not store.needs_priors(gid)

    # the client's glossary now also covers "Quest"
    path = job_dir / "s3" / "glossary.v1.zh.json"
    terms = {**TERMS, "Quest": {**TERMS["Quest"], "locked": True,
                                "source": "client glossary late.xlsx"}}
    path.write_text(json.dumps({"payload": {"terms": terms}}))
    assert store.fill_priors(
        gid, pe_source.priors(job_dir, "zh", "glossary")) == 1
    quest = _by_uid(store, gid)["term:Quest"]
    assert (quest["prior"], quest["prior_detail"]) == (
        "locked", "client glossary late.xlsx")
    assert store.needs_priors(gid, max_age=-1)     # stale again later
