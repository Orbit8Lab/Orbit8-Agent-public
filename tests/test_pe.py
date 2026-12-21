"""Post-editing workbench, stage 1: store, API, and the boundary that keeps
it out of the agent (docs/POST_EDITING.md)."""
from __future__ import annotations

import ast
import io
import json
import threading
from pathlib import Path

import pytest

from orbit8.memory import RunDB
from orbit8.pe import source as pe_source
from orbit8.pe.store import Conflict, Invalid, Locked, NotFound, PEStore
from orbit8.pe.textdiff import edit_distance
from orbit8.schemas import Domain, UniqueString

ROWS = [  # uid, source, status, target, resolution
    ("u0000", "Start Game", "accepted", "开始游戏", "translated"),
    ("u0001", "Hm... hey, little bee.", "mtpe", "嗯……嘿，小蜜蜂。", "low_confidence"),
    ("u0002", "Press {Text} to jump", "flagged", "按{Text}跳", "translated"),
    ("u0003", "Sprint", "mtpe", "冲刺", "domain_policy"),
    ("u0004", "Untranslated", "pending", None, None),
]


def _seed_run_db(job_dir: Path, locale: str = "zh") -> None:
    (job_dir / "runs").mkdir(parents=True, exist_ok=True)
    db = RunDB(job_dir / "runs" / f"{locale}.db")
    db.seed([UniqueString(uid=u, text=t, keys=[f"K_{u}"]) for u, t, *_ in ROWS])
    db.label("u0003", Domain.DIALOGUE, 0.9)
    for uid, _t, status, target, resolution in ROWS:
        if status != "pending":
            db.record(uid, status=status, target=target, resolution=resolution)
    db.conn.close()


@pytest.fixture
def store(tmp_path: Path) -> PEStore:
    return PEStore(tmp_path / "pe" / "pe.db")


def _session(store: PEStore, tmp_path: Path, scope="mtpe_queue") -> dict:
    job_dir = tmp_path / "jobs" / "j1"
    if not (job_dir / "runs" / "zh.db").exists():
        _seed_run_db(job_dir)
    segs = pe_source.job_segments(job_dir, "zh", scope)
    return store.create_session(tenant_id="default", job_id="j1", locale="zh",
                                source_lang="en", scope=scope, segments=segs,
                                by="operator")


def _first(store: PEStore, session: dict) -> dict:
    return store.segments(session["id"])["items"][0]


# ------------------------------------------------------------- source

def test_scopes_pick_the_right_strings(tmp_path: Path):
    job_dir = tmp_path / "j"
    _seed_run_db(job_dir)
    queue = pe_source.job_segments(job_dir, "zh", "mtpe_queue")
    assert [s["uid"] for s in queue] == ["u0001", "u0002", "u0003"]
    assert [s["mtpe_reason"] for s in queue] == [
        "low_confidence", "lqa_flagged", "domain_policy"]
    everything = pe_source.job_segments(job_dir, "zh", "all")
    assert [s["uid"] for s in everything] == ["u0000", "u0001", "u0002", "u0003"]
    # reading never created or migrated anything
    with pytest.raises(pe_source.SourceError, match="no translations"):
        pe_source.job_segments(job_dir, "ja", "all")
    assert not (job_dir / "runs" / "ja.db").exists()
    with pytest.raises(pe_source.SourceError, match="unknown scope"):
        pe_source.job_segments(job_dir, "zh", "everything")


# -------------------------------------------------------------- store

def test_session_snapshot_and_progress(store, tmp_path):
    session = _session(store, tmp_path)
    assert session["status"] == "open" and session["segment_count"] == 3
    assert session["progress"]["untouched"] == 3
    seg = _first(store, session)
    assert seg["mt_target"] == seg["target"] == "嗯……嘿，小蜜蜂。"
    assert seg["keys"] == ["K_u0001"] and seg["version"] == 0


def test_sessions_on_one_language_run_side_by_side(store, tmp_path):
    """Two vendors, or a second pass: each session has its own snapshot,
    and editing one never touches the other."""
    first = _session(store, tmp_path)
    second = _session(store, tmp_path, scope="all")
    assert first["id"] != second["id"] and second["status"] == "open"
    store.save(_first(store, first)["id"], target="甲", status="confirmed",
               base_version=0, by="a")
    other = _first(store, second)
    assert other["status"] == "untouched" and other["target"] != "甲"
    assert {s["id"] for s in store.sessions_for_job("j1")} == {
        first["id"], second["id"]}


def test_save_records_an_append_only_training_revision(store, tmp_path):
    seg = _first(store, _session(store, tmp_path))
    saved = store.save(seg["id"], target="嗯……嘿，小蜜蜂！", status="draft",
                       base_version=0, by="pe1", time_spent_ms=4200)
    assert saved["version"] == 1 and saved["status"] == "draft"
    assert saved["mt_target"] == "嗯……嘿，小蜜蜂。"            # never changes
    final = store.save(seg["id"], target="嗯，嘿，小蜜蜂。", status="confirmed",
                       base_version=1, by="pe1", origin="ai",
                       origin_detail={"model": "deepseek"}, time_spent_ms=999_999_999)
    revs = store.revisions(seg["id"])
    assert [r["version"] for r in revs] == [1, 2]
    assert revs[0]["previous_target"] == "嗯……嘿，小蜜蜂。"
    assert revs[1]["origin"] == "ai" and revs[1]["origin_detail"] == {"model": "deepseek"}
    assert 0 < revs[1]["edit_from_mt"] <= 1
    # one save cannot claim more than 30 minutes
    assert revs[1]["time_spent_ms"] == 30 * 60 * 1000
    assert final["time_spent_ms"] == 4200 + 30 * 60 * 1000


def test_unchanged_autosave_adds_time_not_a_revision(store, tmp_path):
    seg = _first(store, _session(store, tmp_path))
    store.save(seg["id"], target="x", status="draft", base_version=0, by="a")
    again = store.save(seg["id"], target="x", status="draft", base_version=1,
                       by="a", time_spent_ms=500)
    assert again["version"] == 1 and again["time_spent_ms"] == 500
    assert len(store.revisions(seg["id"])) == 1


def test_stale_save_is_refused_with_the_current_segment(store, tmp_path):
    seg = _first(store, _session(store, tmp_path))
    store.save(seg["id"], target="A", status="draft", base_version=0, by="pe1")
    with pytest.raises(Conflict) as err:
        store.save(seg["id"], target="B", status="draft", base_version=0, by="pe2")
    assert err.value.current["target"] == "A"
    assert store.segment(seg["id"])["target"] == "A"


def test_locks(store, tmp_path, monkeypatch):
    seg = _first(store, _session(store, tmp_path))
    store.lock(seg["id"], by="pe1")
    with pytest.raises(Locked) as err:
        store.save(seg["id"], target="B", status="draft", base_version=0, by="pe2")
    assert err.value.holder == "pe1"
    with pytest.raises(Locked):
        store.lock(seg["id"], by="pe2")
    store.save(seg["id"], target="A", status="draft", base_version=0, by="pe1")
    store.unlock(seg["id"], by="pe2")                     # not theirs: no-op
    assert store.segment(seg["id"])["lock_by"] == "pe1"
    # an expired lock is free for anyone
    import orbit8.pe.store as store_mod
    real = store_mod.time.time
    monkeypatch.setattr(store_mod.time, "time", lambda: real() + 3600)
    assert store.segment(seg["id"])["lock_by"] is None
    assert store.lock(seg["id"], by="pe2")["lock_by"] == "pe2"


def test_validation(store, tmp_path):
    seg = _first(store, _session(store, tmp_path))
    for kwargs in ({"status": "untouched"}, {"status": "done"},
                   {"origin": "magic"}, {"target": "", "status": "confirmed"},
                   {"target": "x" * 20_001}):
        args = {"target": "ok", "status": "draft", "base_version": 0, "by": "a",
                **kwargs}
        with pytest.raises(Invalid):
            store.save(seg["id"], **args)
    with pytest.raises(NotFound):
        store.segment(999_999)


def test_lifecycle_submit_approve_send_back(store, tmp_path):
    session = _session(store, tmp_path)
    segs = store.segments(session["id"])["items"]
    with pytest.raises(Conflict) as err:
        store.submit(session["id"], by="pe1")
    assert err.value.detail["undecided"] == {"untouched": 3}

    for seg, status in zip(segs, ["confirmed", "confirmed", "rejected"]):
        store.save(seg["id"], target=seg["target"] + "!", status=status,
                   base_version=0, by="pe1")
    assert store.submit(session["id"], by="pe1")["status"] == "submitted"
    # a submitted session is frozen for editors
    with pytest.raises(Conflict, match="submitted"):
        store.save(segs[0]["id"], target="late", status="draft",
                   base_version=1, by="pe1")
    with pytest.raises(Invalid):
        store.send_back(session["id"], by="lead", note="  ")
    reopened = store.send_back(session["id"], by="lead", note="fix row 3")
    assert reopened["status"] == "open" and reopened["submitted_by"] is None
    store.submit(session["id"], by="pe1")
    approved = store.approve(session["id"], by="lead", note="good")
    assert approved["status"] == "approved" and approved["approved_by"] == "lead"
    with pytest.raises(Conflict):
        store.approve(session["id"], by="lead")
    assert [e["kind"] for e in store.events(session["id"])] == [
        "created", "submitted", "sent_back", "submitted", "approved"]
    # approved frees the locale for a new session
    assert _session(store, tmp_path, scope="all")["status"] == "open"


def test_search_filter_and_paging(store, tmp_path):
    session = _session(store, tmp_path, scope="all")
    sid = session["id"]
    assert store.segments(sid, query="bee")["total"] == 1
    assert store.segments(sid, query="K_u0003")["total"] == 1      # by key
    assert store.segments(sid, query="100%")["total"] == 0          # escaped
    page = store.segments(sid, offset=1, limit=2)
    assert page["total"] == 4 and [s["uid"] for s in page["items"]] == ["u0001", "u0002"]
    seg = page["items"][0]
    store.save(seg["id"], target="x", status="confirmed", base_version=0, by="a")
    assert store.segments(sid, statuses=["confirmed"])["total"] == 1
    with pytest.raises(Invalid):
        store.segments(sid, statuses=["weird"])


def test_concurrent_saves_one_wins(store, tmp_path):
    """Two editors racing on one segment from the same version: exactly
    one save lands, the other gets a conflict — never a silent overwrite."""
    seg = _first(store, _session(store, tmp_path))
    results = []

    def edit(text):
        try:
            store.save(seg["id"], target=text, status="draft", base_version=0,
                       by=text)
            results.append("ok")
        except Conflict:
            results.append("conflict")

    threads = [threading.Thread(target=edit, args=(f"v{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 1 and results.count("conflict") == 7
    assert len(store.revisions(seg["id"])) == 1


def test_delete_job_and_schema_version(store, tmp_path):
    _session(store, tmp_path)
    assert store.delete_job("j1") == 1
    assert store.sessions_for_job("j1") == []
    assert store.allow_training("default") is False            # opt-in only
    import sqlite3
    conn = sqlite3.connect(store.path)
    conn.execute("PRAGMA user_version = 99")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="newer"):
        PEStore(store.path)


@pytest.mark.parametrize("a,b,expected", [
    ("", "", 0.0), ("abc", "abc", 0.0), ("abc", "abd", 0.3333),
    ("", "abc", 1.0), ("开始游戏", "开始", 0.5)])
def test_edit_distance(a, b, expected):
    assert edit_distance(a, b) == expected


# ----------------------------------------------------------- boundary

FORBIDDEN = ("orchestrator", "controller", "graphs", "server")


def test_pe_package_does_not_import_the_agent():
    """docs/POST_EDITING.md D9: the workbench is not part of the agent."""
    root = Path(__file__).resolve().parents[1] / "src" / "orbit8" / "pe"
    offenders = []
    for path in root.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.ImportFrom):
                names = [(node.module or "")] + [a.name for a in node.names]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            for name in names:
                parts = name.split(".")
                if any(p in FORBIDDEN for p in parts) or name == "chat":
                    offenders.append(f"{path.name}: {name}")
    assert not offenders, offenders


# ---------------------------------------------------------------- API

fastapi = pytest.importorskip("fastapi")


@pytest.fixture
def client(tmp_path: Path):
    from fastapi.testclient import TestClient

    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    jobs = tmp_path / "jobs"
    return TestClient(create_app(jobs_root=jobs,
                                 runner=JobRunner(jobs, dry_run=True)))


def _job(client) -> str:
    r = client.post("/jobs", files={"file": ("s.json", io.BytesIO(b'{"K":"v"}'))},
                    data={"game": "G", "source_lang": "en",
                          "target_locales": "zh,ja", "autostart": "false"})
    jid = r.json()["job_id"]
    _seed_run_db(client.app.state.jobs_root / jid)
    return jid


def test_api_end_to_end(client):
    jid = _job(client)
    assert client.post(f"/jobs/{jid}/pe/sessions",
                       json={"locale": "ko"}).status_code == 400
    assert client.post(f"/jobs/{jid}/pe/sessions",
                       json={"locale": "ja"}).status_code == 409    # no DB
    r = client.post(f"/jobs/{jid}/pe/sessions", json={"locale": "zh"})
    assert r.status_code == 201
    sid = r.json()["id"]
    dup = client.post(f"/jobs/{jid}/pe/sessions", json={"locale": "zh"})
    assert dup.status_code == 201 and dup.json()["id"] != sid   # side by side
    assert client.delete(f"/pe/sessions/{dup.json()['id']}").status_code == 200

    page = client.get(f"/pe/sessions/{sid}/segments",
                      params={"status": "untouched", "limit": 2}).json()
    assert page["total"] == 3 and len(page["items"]) == 2
    seg = page["items"][0]

    assert client.post(f"/pe/segments/{seg['id']}/lock").status_code == 200
    ok = client.put(f"/pe/segments/{seg['id']}", json={
        "target": "嗯，嘿，小蜜蜂。", "status": "confirmed", "base_version": 0,
        "time_spent_ms": 3000})
    assert ok.status_code == 200 and ok.json()["version"] == 1
    stale = client.put(f"/pe/segments/{seg['id']}", json={
        "target": "x", "status": "draft", "base_version": 0})
    assert stale.status_code == 409
    assert stale.json()["detail"]["current"]["target"] == "嗯，嘿，小蜜蜂。"
    bad = client.put(f"/pe/segments/{seg['id']}", json={
        "target": "x", "status": "nope", "base_version": 1})
    assert bad.status_code == 400

    revs = client.get(f"/pe/segments/{seg['id']}/revisions").json()
    assert revs[0]["previous_target"] == "嗯……嘿，小蜜蜂。"

    early = client.post(f"/pe/sessions/{sid}/submit")
    assert early.status_code == 409
    assert early.json()["detail"]["undecided"] == {"untouched": 2}
    for s in client.get(f"/pe/sessions/{sid}/segments",
                        params={"status": "untouched"}).json()["items"]:
        client.put(f"/pe/segments/{s['id']}", json={
            "target": s["target"], "status": "confirmed", "base_version": 0})
    assert client.post(f"/pe/sessions/{sid}/submit").json()["status"] == "submitted"
    assert client.post(f"/pe/sessions/{sid}/send-back",
                       json={}).status_code == 400
    approved = client.post(f"/pe/sessions/{sid}/approve", json={"note": "ok"})
    assert approved.json()["status"] == "approved"
    assert approved.json()["progress"]["confirmed"] == 3
    listed = client.get(f"/jobs/{jid}/pe/sessions").json()
    assert [s["id"] for s in listed] == [sid]
    assert client.get("/pe/sessions/nope").status_code == 404


def test_api_lock_conflict_is_423(client, monkeypatch, tmp_path):
    jid = _job(client)
    sid = client.post(f"/jobs/{jid}/pe/sessions", json={"locale": "zh"}).json()["id"]
    seg = client.get(f"/pe/sessions/{sid}/segments").json()["items"][0]
    client.app.state.pe_store.lock(seg["id"], by="someone-else")
    r = client.put(f"/pe/segments/{seg['id']}", json={
        "target": "x", "status": "draft", "base_version": 0})
    assert r.status_code == 423 and r.json()["detail"]["lock_by"] == "someone-else"


def test_deleting_a_job_deletes_its_sessions(client):
    jid = _job(client)
    client.post(f"/jobs/{jid}/pe/sessions", json={"locale": "zh"})
    assert client.delete(f"/jobs/{jid}").status_code == 204
    assert client.app.state.pe_store.sessions_for_job(jid) == []


def test_pe_database_lives_beside_the_jobs_root(client, tmp_path):
    assert client.app.state.pe_store.path == (tmp_path / "pe" / "pe.db").resolve()


# ------------------------------------------------- kinds, pivot, migration

JA_ROWS = {"u0000": "ゲーム開始", "u0001": "あ、ミツバチ。", "u0003": "ダッシュ"}


def _seed_ja(job_dir: Path) -> None:
    db = RunDB(job_dir / "runs" / "ja.db")
    db.seed([UniqueString(uid=u, text=t, keys=[f"K_{u}"]) for u, t, *_ in ROWS])
    for uid, target in JA_ROWS.items():
        db.record(uid, status="accepted", target=target, resolution="translated")
    db.conn.close()


def _seed_glossary(job_dir: Path, *, frozen: bool) -> None:
    s3 = job_dir / "s3"
    s3.mkdir(parents=True, exist_ok=True)
    zh = {"Bee": {"translation": "蜜蜂", "type": "role", "context_sample": "little bee",
                  "locked": True},
          "Drum": {"translation": "小鼓", "type": "item"}}
    ja = {"Bee": {"translation": "ミツバチ", "type": "role"}}
    for loc, terms in (("zh", zh), ("ja", ja)):
        if frozen:
            (s3 / f"glossary.v1.{loc}.json").write_text(json.dumps(
                {"payload": {"terms": terms}}, ensure_ascii=False))
        else:
            (s3 / f"t1.{loc}.staged.json").write_text(json.dumps(
                {"terms": terms}, ensure_ascii=False))
    (s3 / "glossary_delta.json").write_text(json.dumps({"payload": {
        "new_terms": [], "conflicts": [{"term": "bee", "issue": "variant_cluster",
                                        "variants": ["Bee", "little bee"],
                                        "recommendation": "Standardize."}]}}))


def test_pivot_sentences_show_the_pivot_and_keep_the_original(tmp_path):
    job_dir = tmp_path / "j"
    _seed_run_db(job_dir)
    _seed_ja(job_dir)
    segs = {s["uid"]: s for s in pe_source.job_segments(job_dir, "zh", "mtpe_queue",
                                                         pivot="ja")}
    assert segs["u0001"]["source"] == "あ、ミツバチ。"
    assert segs["u0001"]["original_source"] == "Hm... hey, little bee."
    # ja has no translation of u0002: the original source stays
    assert segs["u0002"]["source"] == "Press {Text} to jump"
    assert segs["u0002"]["original_source"] is None


@pytest.mark.parametrize("frozen,which", [(False, "staged"), (True, "v1")])
def test_glossary_segments(tmp_path, frozen, which):
    job_dir = tmp_path / "j"
    _seed_glossary(job_dir, frozen=frozen)
    segs, used = pe_source.glossary_segments(job_dir, "zh")
    assert used == which
    bee = next(s for s in segs if s["uid"] == "term:Bee")
    assert (bee["source"], bee["mt_target"], bee["domain"]) == ("Bee", "蜜蜂", "role")
    assert bee["mtpe_reason"] == "locked_term" and bee["string_type"] == "term"
    assert "little bee" in bee["findings"][0]["message"]       # conflict
    drum = next(s for s in segs if s["uid"] == "term:Drum")
    assert drum["findings"] == [] and drum["mtpe_reason"] is None
    # pivot: the ja rendering is shown as the source, term kept as original
    piv, _ = pe_source.glossary_segments(job_dir, "zh", pivot="ja")
    bee = next(s for s in piv if s["uid"] == "term:Bee")
    assert (bee["source"], bee["original_source"]) == ("ミツバチ", "Bee")


def test_newest_frozen_glossary_version_wins(tmp_path):
    job_dir = tmp_path / "j"
    _seed_glossary(job_dir, frozen=True)
    (job_dir / "s3" / "glossary.v2.zh.json").write_text(json.dumps(
        {"payload": {"terms": {"Bee": {"translation": "小蜜蜂"}}}}, ensure_ascii=False))
    segs, used = pe_source.glossary_segments(job_dir, "zh")
    assert used == "v2" and [s["mt_target"] for s in segs] == ["小蜜蜂"]
    with pytest.raises(pe_source.SourceError, match="no glossary"):
        pe_source.glossary_segments(job_dir, "ko")


def test_glossary_and_sentence_sessions_run_side_by_side(store, tmp_path):
    _session(store, tmp_path)
    glossary = store.create_session(
        tenant_id="default", job_id="j1", locale="zh", source_lang="en",
        scope="staged", kind="glossary",
        segments=[{"uid": "term:Bee", "source": "Bee", "mt_target": "蜜蜂"}], by="a")
    assert glossary["kind"] == "glossary"
    again = store.create_session(                  # a second glossary pass
        tenant_id="default", job_id="j1", locale="zh", source_lang="en",
        scope="staged", kind="glossary",
        segments=[{"uid": "term:Bee", "source": "Bee", "mt_target": "蜜蜂"}], by="a")
    assert again["id"] != glossary["id"]
    with pytest.raises(Invalid):
        store.create_session(tenant_id="default", job_id="j1", locale="ja",
                             source_lang="en", scope="x", kind="poem",
                             segments=[{"uid": "a", "source": "a", "mt_target": "b"}],
                             by="a")


def test_migration_from_schema_v1_keeps_existing_sessions(tmp_path):
    """Production already has a v1 pe.db (stage 1 is deployed)."""
    import sqlite3
    path = tmp_path / "pe.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE sessions (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,
            job_id TEXT NOT NULL, locale TEXT NOT NULL, source_lang TEXT,
            title TEXT, scope TEXT NOT NULL, status TEXT NOT NULL,
            segment_count INTEGER NOT NULL DEFAULT 0, created_by TEXT,
            created_at TEXT NOT NULL, submitted_by TEXT, submitted_at TEXT,
            approved_by TEXT, approved_at TEXT);
        CREATE INDEX idx_sessions_job ON sessions(job_id, locale);
        CREATE TABLE segments (id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL, seq INTEGER NOT NULL, uid TEXT NOT NULL,
            keys_json TEXT NOT NULL DEFAULT '[]', context TEXT, domain TEXT,
            string_type TEXT, source TEXT NOT NULL, mt_target TEXT NOT NULL,
            mtpe_reason TEXT, findings_json TEXT NOT NULL DEFAULT '[]',
            target TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'untouched',
            version INTEGER NOT NULL DEFAULT 0, lock_by TEXT, lock_until REAL,
            updated_by TEXT, updated_at TEXT,
            time_spent_ms INTEGER NOT NULL DEFAULT 0, UNIQUE(session_id, uid));
        INSERT INTO sessions VALUES ('old', 'default', 'j1', 'zh', 'en', 't',
            'mtpe_queue', 'open', 1, 'a', '2026-11-12T00:00:00+00:00',
            NULL, NULL, NULL, NULL);
        INSERT INTO segments (session_id, seq, uid, source, mt_target, target)
            VALUES ('old', 0, 'u1', 'Hi', '嗨', '嗨');
        PRAGMA user_version = 1;
    """)
    conn.close()
    store = PEStore(path)
    old = store.session("old")
    assert (old["kind"], old["pivot_lang"]) == ("sentence", None)
    seg = store.segments("old")["items"][0]
    assert seg["original_source"] is None
    store.save(seg["id"], target="你好", status="confirmed", base_version=0, by="a")
    from orbit8.pe.store import SCHEMA_VERSION
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_api_language_pair_and_glossary(client):
    jid = _job(client)
    job_dir = client.app.state.jobs_root / jid
    _seed_ja(job_dir)
    _seed_glossary(job_dir, frozen=True)
    post = lambda **body: client.post(f"/jobs/{jid}/pe/sessions", json=body)
    assert post(locale="zh", source_lang="zh").status_code == 400     # = target
    assert post(locale="zh", source_lang="fr").status_code == 400     # not on job
    pivot = post(locale="zh", source_lang="ja")
    assert pivot.status_code == 201 and pivot.json()["pivot_lang"] == "ja"
    seg = client.get(f"/pe/sessions/{pivot.json()['id']}/segments").json()["items"][0]
    assert seg["source"] == "あ、ミツバチ。"
    assert seg["original_source"] == "Hm... hey, little bee."
    same = post(locale="ja", source_lang="en", scope="all")            # the job's own source
    assert same.status_code == 201 and same.json()["pivot_lang"] is None
    glossary = post(locale="zh", kind="glossary")
    assert glossary.status_code == 201
    assert (glossary.json()["kind"], glossary.json()["scope"]) == ("glossary", "v1")
    assert post(locale="zh", kind="poem").status_code == 400


# ------------------------------------- glossary editing: add, remove, resolve

def _glossary_session(store, tmp_path, *, conflict=True):
    job_dir = tmp_path / "jobs" / "j1"
    _seed_glossary(job_dir, frozen=False)
    if not conflict:
        (job_dir / "s3" / "glossary_delta.json").unlink()
    segs, which = pe_source.glossary_segments(job_dir, "zh")
    return store.create_session(tenant_id="default", job_id="j1", locale="zh",
                                source_lang="en", scope=which, kind="glossary",
                                segments=segs, by="a")


def _by_source(store, sid):
    return {s["source"]: s for s in store.segments(sid)["items"]}


def test_glossary_conflicts_come_first(tmp_path):
    job_dir = tmp_path / "j"
    _seed_glossary(job_dir, frozen=False)
    (job_dir / "s3" / "t1.zh.staged.json").write_text(json.dumps({"terms": {
        "Drum": {"translation": "小鼓"}, "Sprint": {"translation": "冲刺"},
        "Bee": {"translation": "蜜蜂"}}}, ensure_ascii=False))
    segs, _ = pe_source.glossary_segments(job_dir, "zh")
    assert [s["source"] for s in segs] == ["Bee", "Drum", "Sprint"]


def test_conflicted_term_needs_a_resolution_to_confirm(store, tmp_path):
    session = _glossary_session(store, tmp_path)
    bee = _by_source(store, session["id"])["Bee"]
    with pytest.raises(Invalid, match="glossary conflict"):
        store.save(bee["id"], target="蜜蜂", status="confirmed", base_version=0, by="a")
    saved = store.save(bee["id"], target="蜜蜂", status="confirmed", base_version=0,
                       by="a", resolution="separate_term",
                       note="'little bee' is descriptive; add War Drum separately")
    assert (saved["resolution"], saved["status"]) == ("separate_term", "confirmed")
    rev = store.revisions(bee["id"])[-1]
    assert rev["resolution"] == "separate_term" and "descriptive" in rev["note"]
    # None keeps the note; "" clears it
    kept = store.save(bee["id"], target="蜜蜂", status="draft", base_version=1, by="a")
    assert kept["note"].startswith("'little bee'")
    cleared = store.save(bee["id"], target="蜜蜂", status="draft", base_version=2,
                         by="a", note="")
    assert cleared["note"] is None
    with pytest.raises(Invalid):
        store.save(bee["id"], target="x", status="draft", base_version=3, by="a",
                   resolution="maybe")


def test_note_only_change_is_a_revision(store, tmp_path):
    session = _glossary_session(store, tmp_path, conflict=False)
    drum = _by_source(store, session["id"])["Drum"]
    store.save(drum["id"], target="小鼓", status="draft", base_version=0, by="a",
               note="check with the client")
    assert len(store.revisions(drum["id"])) == 1


def test_remove_term_and_submit(store, tmp_path):
    session = _glossary_session(store, tmp_path, conflict=False)
    segs = _by_source(store, session["id"])
    removed = store.save(segs["Drum"]["id"], target="", status="removed",
                         base_version=0, by="a", note="not a term")
    assert removed["status"] == "removed"
    store.save(segs["Bee"]["id"], target="蜜蜂", status="confirmed", base_version=0,
               by="a")
    assert store.submit(session["id"], by="a")["progress"]["removed"] == 1


def test_sentence_sessions_cannot_remove_or_resolve(store, tmp_path):
    seg = _first(store, _session(store, tmp_path))
    for kwargs in ({"status": "removed"}, {"resolution": "same_term"}):
        args = {"target": "x", "status": "draft", "base_version": 0, "by": "a",
                **kwargs}
        with pytest.raises(Invalid, match="glossary sessions only"):
            store.save(seg["id"], **args)
    with pytest.raises(Invalid, match="glossary sessions"):
        store.add_term(seg["session_id"], term="X", target="y", by="a")
    # notes work on sentences too
    assert store.save(seg["id"], target="x", status="draft", base_version=0,
                      by="a", note="tone?")["note"] == "tone?"


def test_add_term(store, tmp_path):
    session = _glossary_session(store, tmp_path)
    added = store.add_term(session["id"], term="War Drum", target="战鼓",
                           term_type="item", note="split from Drum", by="a")
    assert added["added"] is True and added["status"] == "draft"
    assert (added["source"], added["target"], added["mt_target"]) == (
        "War Drum", "战鼓", "")
    assert added["seq"] == 2 and added["domain"] == "item"
    assert store.revisions(added["id"])[0]["origin"] == "human"
    assert store.session(session["id"])["segment_count"] == 3
    for term in ("war drum", "Bee"):                     # case-insensitive
        with pytest.raises(Conflict, match="already in this session"):
            store.add_term(session["id"], term=term, target="x", by="a")
    with pytest.raises(Invalid):
        store.add_term(session["id"], term=" ", target="x", by="a")
    with pytest.raises(Invalid):
        store.add_term(session["id"], term="New", target=" ", by="a")
    assert "term_added" in [e["kind"] for e in store.events(session["id"])]


def test_has_findings_filter(store, tmp_path):
    session = _glossary_session(store, tmp_path)
    page = store.segments(session["id"], has_findings=True)
    assert [s["source"] for s in page["items"]] == ["Bee"]


def test_migration_from_v2_adds_notes_and_terms(tmp_path):
    import sqlite3
    path = tmp_path / "pe.db"
    store = PEStore(path)                              # current schema
    conn = sqlite3.connect(path)
    # rebuild as v2: drop the v3 columns by recreating minimal tables
    conn.executescript("""
        DROP TABLE revisions; DROP TABLE segments;
        CREATE TABLE segments (id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL, seq INTEGER NOT NULL, uid TEXT NOT NULL,
            keys_json TEXT NOT NULL DEFAULT '[]', context TEXT, domain TEXT,
            string_type TEXT, source TEXT NOT NULL, original_source TEXT,
            mt_target TEXT NOT NULL, mtpe_reason TEXT,
            findings_json TEXT NOT NULL DEFAULT '[]', target TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'untouched',
            version INTEGER NOT NULL DEFAULT 0, lock_by TEXT, lock_until REAL,
            updated_by TEXT, updated_at TEXT,
            time_spent_ms INTEGER NOT NULL DEFAULT 0, UNIQUE(session_id, uid));
        CREATE TABLE revisions (id INTEGER PRIMARY KEY AUTOINCREMENT,
            segment_id INTEGER NOT NULL, session_id TEXT NOT NULL,
            version INTEGER NOT NULL, previous_target TEXT NOT NULL,
            target TEXT NOT NULL, status TEXT NOT NULL, origin TEXT NOT NULL,
            origin_detail TEXT, edit_distance REAL NOT NULL,
            edit_from_mt REAL NOT NULL, time_spent_ms INTEGER NOT NULL DEFAULT 0,
            by TEXT, at TEXT NOT NULL);
        INSERT INTO sessions (id, tenant_id, job_id, locale, scope, kind, status,
            created_at) VALUES ('s2', 'default', 'j', 'zh', 'staged', 'glossary',
            'open', '2026-11-13T00:00:00+00:00');
        INSERT INTO segments (session_id, seq, uid, source, mt_target, target)
            VALUES ('s2', 0, 'term:Bee', 'Bee', '蜜蜂', '蜜蜂');
        PRAGMA user_version = 2;
    """)
    conn.close()
    store = PEStore(path)
    seg = store.segments("s2")["items"][0]
    assert seg["note"] is None and seg["added"] is False
    store.save(seg["id"], target="蜜蜂", status="removed", base_version=0, by="a",
               note="dup")
    assert store.revisions(seg["id"])[0]["note"] == "dup"


def test_api_glossary_editing(client):
    jid = _job(client)
    _seed_glossary(client.app.state.jobs_root / jid, frozen=True)
    sid = client.post(f"/jobs/{jid}/pe/sessions",
                      json={"locale": "zh", "kind": "glossary"}).json()["id"]
    added = client.post(f"/pe/sessions/{sid}/terms",
                        json={"term": "War Drum", "target": "战鼓", "type": "item"})
    assert added.status_code == 201 and added.json()["added"] is True
    assert client.post(f"/pe/sessions/{sid}/terms",
                       json={"term": "war drum", "target": "x"}).status_code == 409
    conflicts = client.get(f"/pe/sessions/{sid}/segments",
                           params={"has_findings": "true"}).json()
    bee = conflicts["items"][0]
    assert conflicts["total"] == 1 and bee["source"] == "Bee"
    no_res = client.put(f"/pe/segments/{bee['id']}", json={
        "target": "蜜蜂", "status": "confirmed", "base_version": 0})
    assert no_res.status_code == 400
    ok = client.put(f"/pe/segments/{bee['id']}", json={
        "target": "蜜蜂", "status": "confirmed", "base_version": 0,
        "resolution": "same_term", "note": "little bee is descriptive"})
    assert ok.status_code == 200 and ok.json()["resolution"] == "same_term"


# ------------------------------------------- stage 3: glossary panel + QA

from orbit8.pe import qa as pe_qa                  # noqa: E402


def _glossary(terms):
    from orbit8.glossary import Glossary
    return Glossary.from_layers("G", "zh", t1={"terms": terms})


def test_segment_terms_longest_match_locked_and_in_target():
    g = _glossary({"Ember": {"translation": "余烬"},
                   "Ember Warden": {"translation": "守望者", "locked": True}})
    seg = {"uid": "u", "source": "Find your Ember Warden"}
    terms = pe_qa.segment_terms(g, seg, "找到你的守望者")
    # "Ember" is covered by the longer term, so only one applies
    assert [(t["term"], t["locked"], t["in_target"]) for t in terms] == [
        ("Ember Warden", True, True)]
    assert pe_qa.segment_terms(None, seg, "x") == []


def test_pivot_segments_are_matched_and_checked_on_the_original():
    g = _glossary({"Bee": {"translation": "蜜蜂", "locked": True}})
    seg = {"uid": "u", "source": "あ、ミツバチ。", "original_source": "Oh, a bee."}
    assert [t["term"] for t in pe_qa.segment_terms(g, seg, "")] == ["Bee"]
    found = pe_qa.check(seg, "嗯，一只鸟。", kind="sentence", source_lang="en",
                        locale="zh", glossary=g)
    assert [f["bug_type"] for f in found] == ["terminology"]


def test_check_reuses_the_gate_and_glossary_sessions_skip_terms():
    g = _glossary({"Bee": {"translation": "蜜蜂", "locked": True}})
    seg = {"uid": "u", "source": "Press {Text} to jump, bee"}
    found = pe_qa.check(seg, "按跳", kind="sentence", source_lang="en",
                        locale="zh", glossary=g)
    assert {f["bug_type"] for f in found} >= {"placeholder"}
    assert all(f["source"] == "qa" for f in found)
    term = {"uid": "term:Bee", "source": "Bee", "domain": "role"}
    assert pe_qa.check(term, "小蜜蜂", kind="glossary", source_lang="en",
                       locale="zh", glossary=g) == []


def test_high_qa_finding_needs_a_note_to_confirm(store, tmp_path):
    seg = _first(store, _session(store, tmp_path))
    high = [{"bug_type": "placeholder", "severity": "high", "message": "m"}]
    with pytest.raises(Invalid, match="high-severity"):
        store.save(seg["id"], target="x", status="confirmed", base_version=0,
                   by="a", qa=high)
    saved = store.save(seg["id"], target="x", status="confirmed", base_version=0,
                       by="a", qa=high, note="the engine adds {Text} itself")
    assert saved["qa"] == high and store.revisions(seg["id"])[0]["qa"] == high
    # drafts are never blocked; qa=None keeps what is stored
    kept = store.save(seg["id"], target="y", status="draft", base_version=1, by="a")
    assert kept["qa"] == high


def test_migration_from_v3_adds_qa(tmp_path):
    import sqlite3
    path = tmp_path / "pe.db"
    PEStore(path)
    conn = sqlite3.connect(path)
    for table in ("segments", "revisions"):
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")
                if r[1] != "qa_json"]
        conn.executescript(f"""
            CREATE TABLE {table}_old AS SELECT {', '.join(cols)} FROM {table};
            DROP TABLE {table}; ALTER TABLE {table}_old RENAME TO {table};""")
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()
    store = PEStore(path)
    assert "qa_json" in [r[1] for r in sqlite3.connect(path).execute(
        "PRAGMA table_info(segments)")]
    assert store.allow_training("default") is False


def test_api_assist_and_qa_on_save(client):
    jid = _job(client)
    job_dir = client.app.state.jobs_root / jid
    _seed_glossary(job_dir, frozen=True)
    sid = client.post(f"/jobs/{jid}/pe/sessions", json={"locale": "zh"}).json()["id"]
    items = client.get(f"/pe/sessions/{sid}/segments").json()["items"]
    bee_line = next(s for s in items if s["uid"] == "u0001")      # "...little bee."
    press = next(s for s in items if s["uid"] == "u0002")         # "Press {Text}..."

    assist = client.get(f"/pe/segments/{bee_line['id']}/assist").json()
    assert assist["glossary"] == "v1"
    assert [(t["term"], t["locked"]) for t in assist["terms"]] == [("Bee", True)]
    assert assist["terms"][0]["in_target"] is True                # 小蜜蜂 has 蜜蜂

    draft = client.put(f"/pe/segments/{press['id']}", json={
        "target": "按跳", "status": "draft", "base_version": 0})
    assert draft.status_code == 200
    assert [f["bug_type"] for f in draft.json()["qa"]] == ["placeholder"]
    blocked = client.put(f"/pe/segments/{press['id']}", json={
        "target": "按跳", "status": "confirmed", "base_version": 1})
    assert blocked.status_code == 400 and "high-severity" in blocked.json()["detail"]
    fixed = client.put(f"/pe/segments/{press['id']}", json={
        "target": "按{Text}跳跃", "status": "confirmed", "base_version": 1})
    assert fixed.status_code == 200 and fixed.json()["qa"] == []

    gsid = client.post(f"/jobs/{jid}/pe/sessions",
                       json={"locale": "zh", "kind": "glossary"}).json()["id"]
    term = client.get(f"/pe/sessions/{gsid}/segments").json()["items"][0]
    g_assist = client.get(f"/pe/segments/{term['id']}/assist").json()
    assert g_assist["terms"] == [] and g_assist["glossary"] == "v1"


# ------------------------------- similar strings together (families)

FAMILY_ROWS = [  # file order; the HP lines and the door lines are families
    ("u0000", "+10 HP"), ("u0001", "Open the door."), ("u0002", "Settings"),
    ("u0003", "+20 HP"), ("u0004", "Open the Door!"), ("u0005", "+35 HP"),
]


def _family_job(tmp_path: Path) -> Path:
    job_dir = tmp_path / "jobs" / "jf"
    (job_dir / "runs").mkdir(parents=True)
    db = RunDB(job_dir / "runs" / "zh.db")
    db.seed([UniqueString(uid=u, text=t, keys=[f"K_{u}", f"K2_{u}"])
             for u, t in FAMILY_ROWS])
    for u, t in FAMILY_ROWS:
        db.record(u, status="mtpe", target=f"zh:{t}", resolution="low_confidence")
    db.conn.close()
    return job_dir


def test_families_group_similar_strings_without_touching_identity(tmp_path):
    segs = pe_source.job_segments(_family_job(tmp_path), "zh", "all")
    assert [s["uid"] for s in segs] == [u for u, _ in FAMILY_ROWS]   # untouched
    by_uid = {s["uid"]: s for s in segs}
    assert by_uid["u0000"]["family"] == by_uid["u0003"]["family"] \
        == by_uid["u0005"]["family"] is not None
    assert by_uid["u0001"]["family"] == by_uid["u0004"]["family"] is not None
    assert by_uid["u0002"]["family"] is None and by_uid["u0002"]["family_size"] == 1
    assert by_uid["u0000"]["family_size"] == 3
    grouped = [s["uid"] for s in sorted(segs, key=lambda s: s["family_seq"])]
    assert grouped == ["u0000", "u0003", "u0005", "u0001", "u0004", "u0002"]


def test_family_order_lists_the_same_segments_with_the_same_keys(store, tmp_path):
    segs = pe_source.job_segments(_family_job(tmp_path), "zh", "all")
    session = store.create_session(tenant_id="default", job_id="jf",
                                   locale="zh", source_lang="en", scope="all",
                                   segments=segs, by="ed")
    file_order = store.segments(session["id"], order="file")["items"]
    family_order = store.segments(session["id"], order="family")["items"]
    assert [s["uid"] for s in file_order] == [u for u, _ in FAMILY_ROWS]
    assert [s["uid"] for s in family_order] == [
        "u0000", "u0003", "u0005", "u0001", "u0004", "u0002"]
    as_set = lambda rows: sorted((s["id"], s["uid"], tuple(s["keys"]), s["seq"])
                                 for s in rows)
    assert as_set(file_order) == as_set(family_order)
    # an edit lands on that one string only
    hp20 = next(s for s in family_order if s["uid"] == "u0003")
    store.save(hp20["id"], target="+20 生命", status="confirmed",
               base_version=0, by="ed")
    after = {s["uid"]: s["target"] for s in store.segments(session["id"])["items"]}
    assert after["u0003"] == "+20 生命" and after["u0000"] == "zh:+10 HP"
    with pytest.raises(Invalid):
        store.segments(session["id"], order="random")


def test_paging_in_family_order_never_repeats_or_drops(store, tmp_path):
    segs = pe_source.job_segments(_family_job(tmp_path), "zh", "all")
    session = store.create_session(tenant_id="default", job_id="jf",
                                   locale="zh", source_lang="en", scope="all",
                                   segments=segs, by="ed")
    seen = []
    for offset in range(0, 6, 4):
        seen += [s["uid"] for s in store.segments(
            session["id"], order="family", offset=offset, limit=4)["items"]]
    assert sorted(seen) == sorted(u for u, _ in FAMILY_ROWS) and len(seen) == 6


def test_migration_from_v4_lists_old_sessions_in_file_order(tmp_path):
    import sqlite3
    path = tmp_path / "pe.db"
    PEStore(path)
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE segments DROP COLUMN family")
    conn.execute("ALTER TABLE segments DROP COLUMN family_size")
    conn.execute("ALTER TABLE segments DROP COLUMN family_seq")
    conn.execute("PRAGMA user_version = 4")
    conn.commit()
    conn.close()
    store = PEStore(path)
    session = _session(store, tmp_path)
    items = store.segments(session["id"], order="family")["items"]
    assert [s["seq"] for s in items] == sorted(s["seq"] for s in items)
    from orbit8.pe.store import SCHEMA_VERSION
    assert sqlite3.connect(path).execute(
        "PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
# ----------------------------------------------- stage 4: TM suggestions

from orbit8.memory import TranslationMemory                 # noqa: E402
from orbit8.pe import tm as pe_tm                           # noqa: E402


def test_tokens_rejoin_to_the_text_and_split_cjk_per_character():
    for text in ("Press {Text} to jump!", "按{Text}跳跃。", "  two  spaces ",
                 "Café — naïve", ""):
        assert "".join(pe_tm.tokens(text)) == text
    assert pe_tm._words("开始游戏") == ["开", "始", "游", "戏"]
    assert pe_tm._words("Open the Door.") == ["open", "the", "door", "."]


@pytest.mark.parametrize("a, b, expected", [
    ("Open the door.", "Open the door.", 100),
    ("Open the door.", "open the door.", 99),      # same words, not identical
    ("Open the door.", "Open the doors.", 75),
    ("开始游戏", "开始新游戏", 80),
    ("Open the door.", "Close the window!", 45),   # 2 words + "!" (#167)
    ("", "x", 0),
])
def test_score(a, b, expected):
    assert pe_tm.score(a, b) == expected


def test_diff_marks_what_the_match_does_not_cover():
    assert pe_tm.diff("Open the red door.", "Open the door.") == [
        ["equal", "Open the "], ["insert", "red "], ["equal", "door."]]
    assert pe_tm.diff("Open it.", "Close it.") == [
        ["delete", "Close"], ["insert", "Open"], ["equal", " it."]]


def _entry(source, target, origin, at=None):
    return {"source": source, "target": target, "origin": origin, "at": at}


def test_ranking_exact_over_fuzzy_and_human_over_machine():
    tm = pe_tm.Index([
        _entry("Open the doors.", "打开那些门。", "machine"),
        _entry("Open the doors.", "把门都打开。", "human"),
        _entry("Open the door.", "开门。", "machine"),        # own MT: hidden
        _entry("Open the door.", "打开门。", "human"),
        _entry("Unrelated line here.", "无关。", "human"),
    ])
    pe = pe_tm.Index([
        _entry("Open the doors.", "把门全部打开。", "pe", at="2026-11-12T01:00:00"),
        _entry("Open the doors.", "打开所有的门。", "pe", at="2026-11-12T02:00:00"),
        _entry("Open the doors.", "把门都打开。", "pe", at="2026-11-12T00:00:00"),
    ])
    got = pe_tm.suggest("Open the door.", mt_target="开门。", indexes=[pe, tm])
    assert [(m["score"], m["origin"], m["target"]) for m in got] == [
        (100, "human", "打开门。"),
        (75, "pe", "打开所有的门。"),         # newest post-edit first
        (75, "pe", "把门全部打开。"),
        (75, "pe", "把门都打开。"),           # the TM's human copy is a repeat
        (75, "machine", "打开那些门。"),
    ]
    assert got[0]["diff"] == []
    assert got[1]["diff"] == [["equal", "Open the "], ["delete", "doors"],
                              ["insert", "door"], ["equal", "."]]
    assert pe_tm.suggest("Open the door.", mt_target="x", indexes=[tm],
                         limit=2)[1]["target"] == "开门。"   # not own MT here


def test_job_tm_is_read_only_and_reloads_when_it_changes(tmp_path):
    path = tmp_path / "assets" / "tm.db"
    assert len(pe_tm.job_tm(path, "zh")) == 0                # no TM yet
    path.parent.mkdir(parents=True)
    tm = TranslationMemory(path)
    tm.store("Start Game", "开始游戏", "zh")
    tm.store("Start Game", "开始", "zh", origin="human")
    tm.store("Start Game", "ゲーム開始", "ja")
    index = pe_tm.job_tm(path, "zh")
    assert sorted((e["origin"], e["target"]) for e in index.entries) == [
        ("human", "开始"), ("machine", "开始游戏")]
    tm.store("Quit Game", "退出游戏", "zh")
    tm.conn.close()
    assert len(pe_tm.job_tm(path, "zh")) == 3


def test_fuzzy_lookup_stays_fast_on_a_realistic_tm():
    import random
    import time
    rng = random.Random(7)
    words = [f"w{i}" for i in range(3000)] + ["the", "a", "to", "of", "you"] * 200
    entries = []
    for i in range(20_000):
        n = rng.randint(4, 18)
        entries.append(_entry(" ".join(rng.choice(words) for _ in range(n)) + ".",
                              f"t{i}", "machine"))
    t0 = time.perf_counter()
    index = pe_tm.Index(entries)
    build = time.perf_counter() - t0
    queries = []
    for e in rng.sample(entries, 40):                 # one word changed each
        parts = e["source"].split(" ")
        parts[rng.randrange(len(parts) - 1)] = "changed"   # keep the "word."
        queries.append((" ".join(parts), e["target"]))
    t0 = time.perf_counter()
    for q, target in queries:
        hits = pe_tm.suggest(q, mt_target="", indexes=[index])
        assert target in [h["target"] for h in hits]   # one word off still matches
    per_lookup = (time.perf_counter() - t0) / len(queries)
    assert build < 3.0, f"index build {build:.2f}s"
    assert per_lookup < 0.05, f"lookup {per_lookup * 1000:.1f}ms"


def test_confirmed_pairs_are_this_jobs_and_languages_sentences(store, tmp_path):
    session = _session(store, tmp_path, scope="all")
    items = store.segments(session["id"])["items"]
    start, bee = items[0], items[1]
    store.save(start["id"], target="开始", status="confirmed", base_version=0,
               by="ed")
    store.save(bee["id"], target="小蜜蜂", status="draft", base_version=0, by="ed")
    pairs = store.confirmed_pairs("j1", "zh")
    assert [(p["source"], p["target"], p["origin"], p["by"]) for p in pairs] == [
        ("Start Game", "开始", "pe", "ed")]
    assert store.confirmed_pairs("j1", "zh", exclude_segment=start["id"]) == []
    assert store.confirmed_pairs("j1", "ja") == []
    assert store.confirmed_pairs("other", "zh") == []


def test_api_tm_matches_and_tm_origin_is_recorded(client):
    jid = _job(client)
    job_dir = client.app.state.jobs_root / jid
    (job_dir / "assets").mkdir(exist_ok=True)
    tm = TranslationMemory(job_dir / "assets" / "tm.db")
    tm.store("Press {Text} to jump", "按{Text}跳", "zh")          # = MT: hidden
    tm.store("Press {Text} to jump!", "按下{Text}跳跃！", "zh", origin="human")
    tm.conn.close()
    sid = client.post(f"/jobs/{jid}/pe/sessions",
                      json={"locale": "zh", "scope": "all"}).json()["id"]
    items = client.get(f"/pe/sessions/{sid}/segments").json()["items"]
    press = next(s for s in items if s["uid"] == "u0002")
    start = next(s for s in items if s["uid"] == "u0000")
    assert client.get(f"/pe/segments/{start['id']}/assist").json()["tm"] == []

    assist = client.get(f"/pe/segments/{press['id']}/assist").json()
    assert [(m["score"], m["origin"], m["target"]) for m in assist["tm"]] == [
        (97, "human", "按下{Text}跳跃！")]   # "!" costs 0.2 (#167)
    assert assist["tm"][0]["diff"][-1] == ["delete", "!"]

    saved = client.put(f"/pe/segments/{press['id']}", json={
        "target": "按下{Text}跳跃！", "status": "confirmed", "base_version": 0,
        "origin": "tm", "origin_detail": {"score": 97, "tm_origin": "human"}})
    assert saved.status_code == 200
    rev = client.get(f"/pe/segments/{press['id']}/revisions").json()[-1]
    assert rev["origin"] == "tm" and rev["origin_detail"]["score"] == 97

    # Re-edited by hand: the segment's own confirmed text is never offered
    # back to it (other segments see it — test_confirmed_pairs_…).
    client.put(f"/pe/segments/{press['id']}", json={
        "target": "按{Text}跳跃", "status": "confirmed", "base_version": 1})
    again = client.get(f"/pe/segments/{press['id']}/assist").json()["tm"]
    assert [(m["origin"], m["target"]) for m in again] == [
        ("human", "按下{Text}跳跃！")]


# ------------------------------------------------ stage 5: AI suggestions

from orbit8.pe import ai as pe_ai                           # noqa: E402


class ScriptedProvider:
    """Answers with a fixed reply and counts calls and tokens."""
    name, model = "scripted", "test-1"

    def __init__(self, reply, tokens=500):
        self.reply, self.per_call = reply, tokens
        self.tokens_spent = 0.0
        self.calls = []

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        self.calls.append(user)
        self.tokens_spent += self.per_call
        return self.reply if isinstance(self.reply, str) else json.dumps(
            self.reply, ensure_ascii=False)


def _bee_session(client):
    jid = _job(client)
    _seed_glossary(client.app.state.jobs_root / jid, frozen=True)   # Bee → 蜜蜂 (locked)
    sid = client.post(f"/jobs/{jid}/pe/sessions", json={"locale": "zh"}).json()["id"]
    items = client.get(f"/pe/sessions/{sid}/segments").json()["items"]
    return sid, next(s for s in items if s["uid"] == "u0001")      # "...little bee."


def _script(client, reply, tokens=500):
    provider = ScriptedProvider(reply, tokens)
    client.app.state.pe_ai_provider = lambda: provider
    return provider


def test_prompt_carries_glossary_style_neighbours_and_request(tmp_path):
    glossary = _glossary({"Bee": {"translation": "蜜蜂", "status": "locked"}})
    seg = {"uid": "u1", "source": "Hm... hey, little bee.", "target": "小鸟",
           "mt_target": "嗯……嘿，小蜜蜂。", "keys": ["DLG_1"], "context": "cave"}
    prompt = pe_ai.build_prompt(
        seg, source_lang="en", locale="zh", pivot_lang=None,
        glossary=glossary, style={"tone": "playful", "do": ["short lines"],
                                  "per_locale_notes": {"zh": "口语化"}},
        neighbours=[{"source": "Who's there?", "target": "谁在那儿？"}],
        tm=[{"score": 90, "origin": "human", "source": "Hey, bee.",
             "target": "嘿，蜜蜂。"}],
        qa=[{"bug_type": "terminology", "severity": "high",
             "message": "Locked term 'Bee' must render as '蜜蜂'"}],
        instruction="make it shorter")
    for needle in ('"Bee" → "蜜蜂"', "Tone: playful", "For zh: 口语化",
                   '"Who\'s there?" → "谁在那儿？"', '90% (human)',
                   "Hm... hey, little bee.", "嗯……嘿，小蜜蜂。", "小鸟",
                   "Locked term 'Bee'", "make it shorter", "DLG_1", "cave"):
        assert needle in prompt, needle


def test_assist_never_calls_the_model(client):
    sid, bee = _bee_session(client)
    provider = _script(client, {"suggestions": []})
    assist = client.get(f"/pe/segments/{bee['id']}/assist").json()
    client.get(f"/pe/sessions/{sid}/segments")
    assert provider.calls == []
    assert assist["ai_budget"]["session_used"] == 0
    assert assist["ai_budget"]["session_limit"] > 0


def test_suggestions_are_qa_checked_for_locked_terms(client):
    _sid, bee = _bee_session(client)
    provider = _script(client, {"suggestions": [
        {"target": "嗯……嘿，小蜜蜂。", "note": "keeps the locked term"},
        {"target": "嗯，嘿，小鸟。", "note": "drops the term"},
        {"target": "嗯……嘿，小蜜蜂。", "note": "duplicate"},
        {"target": "  ", "note": "empty"}]})
    r = client.post(f"/pe/segments/{bee['id']}/suggest", json={})
    assert r.status_code == 200, r.text
    out = r.json()
    assert len(provider.calls) == 1 and out["model"] == "scripted/test-1"
    assert [(s["target"], s["ok"]) for s in out["suggestions"]] == [
        ("嗯……嘿，小蜜蜂。", True), ("嗯，嘿，小鸟。", False)]
    assert out["suggestions"][1]["qa"][0]["bug_type"] == "terminology"
    assert '"Bee" → "蜜蜂"' in provider.calls[0]          # the glossary went in
    assert out["tokens"] == 500 and out["budget"]["session_used"] == 500
    # nothing was applied
    seg = client.get(f"/pe/segments/{bee['id']}").json()
    assert seg["target"] == bee["target"] and seg["version"] == 0


def test_identical_request_is_cached_and_free(client):
    _sid, bee = _bee_session(client)
    provider = _script(client, {"suggestions": [{"target": "小蜜蜂", "note": ""}]})
    first = client.post(f"/pe/segments/{bee['id']}/suggest", json={}).json()
    again = client.post(f"/pe/segments/{bee['id']}/suggest", json={}).json()
    assert len(provider.calls) == 1
    assert again["cached"] is True and again["tokens"] == 0
    assert again["suggestions"] == first["suggestions"]
    assert again["budget"]["session_used"] == 500
    other = client.post(f"/pe/segments/{bee['id']}/suggest",
                        json={"instruction": "more formal"}).json()
    assert other["cached"] is False and len(provider.calls) == 2


def test_budget_is_enforced(client, monkeypatch):
    monkeypatch.setenv("ORBIT8_PE_AI_SESSION_TOKENS", "800")
    _sid, bee = _bee_session(client)
    provider = _script(client, {"suggestions": [{"target": "小蜜蜂"}]}, tokens=500)
    for i, expected in enumerate((200, 200, 429)):
        r = client.post(f"/pe/segments/{bee['id']}/suggest",
                        json={"instruction": f"variant {i}"})
        assert r.status_code == expected, (i, r.text)
    assert "budget" in r.json()["detail"] and len(provider.calls) == 2
    monkeypatch.setenv("ORBIT8_PE_AI_SESSION_TOKENS", "100000")
    monkeypatch.setenv("ORBIT8_PE_AI_USER_DAY_TOKENS", "1000")
    r = client.post(f"/pe/segments/{bee['id']}/suggest", json={"instruction": "x"})
    assert r.status_code == 429 and "24 hours" in r.json()["detail"]


def test_ai_origin_is_recorded_and_bad_input_refused(client):
    sid, bee = _bee_session(client)
    _script(client, "not json at all")
    r = client.post(f"/pe/segments/{bee['id']}/suggest", json={})
    assert r.status_code == 502
    r = client.post(f"/pe/segments/{bee['id']}/suggest",
                    json={"instruction": "x" * 301})
    assert r.status_code == 400
    saved = client.put(f"/pe/segments/{bee['id']}", json={
        "target": "嗯……嘿，小蜜蜂。", "status": "draft", "base_version": 0,
        "origin": "ai", "origin_detail": {"model": "scripted/test-1"}})
    assert saved.status_code == 200
    rev = client.get(f"/pe/segments/{bee['id']}/revisions").json()[-1]
    assert rev["origin"] == "ai" and rev["origin_detail"]["model"] == "scripted/test-1"
    for seg in client.get(f"/pe/sessions/{sid}/segments").json()["items"]:
        client.put(f"/pe/segments/{seg['id']}", json={
            "target": seg["target"], "status": "rejected",
            "base_version": seg["version"]})
    assert client.post(f"/pe/sessions/{sid}/submit").status_code == 200
    assert client.post(f"/pe/segments/{bee['id']}/suggest",
                       json={}).status_code == 409         # not open: no AI


def test_unconfigured_provider_is_503(client, monkeypatch):
    _sid, bee = _bee_session(client)

    def broken():
        raise RuntimeError("DEEPSEEK_API_KEY is not set")
    client.app.state.pe_ai_provider = broken
    r = client.post(f"/pe/segments/{bee['id']}/suggest", json={})
    assert r.status_code == 503 and "not configured" in r.json()["detail"]


def test_neighbours_are_file_order_with_current_targets(store, tmp_path):
    session = _session(store, tmp_path, scope="all")
    items = store.segments(session["id"], order="file")["items"]
    store.save(items[1]["id"], target="小蜜蜂!", status="draft",
               base_version=0, by="ed")
    around = store.neighbours(items[2]["id"], n=1)
    assert [n["uid"] for n in around] == [items[1]["uid"], items[3]["uid"]]
    assert around[0]["target"] == "小蜜蜂!"


def test_a_tm_match_that_breaks_the_glossary_is_flagged(client):
    """#168: a 100% match is not a correct translation if it breaks a
    locked term — the editor and the AI prompt are both told."""
    sid, bee = _bee_session(client)
    jid = client.get(f"/pe/sessions/{sid}").json()["job_id"]
    assets = client.app.state.jobs_root / jid / "assets"
    assets.mkdir(exist_ok=True)
    tm = TranslationMemory(assets / "tm.db")
    tm.store(bee["source"], "嗯……嘿，小鸟。", "zh", origin="human")
    tm.store("Hm, hey, little bee.", "嗯，嘿，小蜜蜂。", "zh", origin="human")
    tm.conn.close()
    matches = client.get(f"/pe/segments/{bee['id']}/assist").json()["tm"]
    breaks = {m["target"]: m["breaks"] for m in matches}
    assert breaks["嗯……嘿，小鸟。"] == {"Bee": "蜜蜂"}
    assert breaks["嗯，嘿，小蜜蜂。"] == {}
    provider = _script(client, {"suggestions": [{"target": "小蜜蜂", "note": ""}]})
    client.post(f"/pe/segments/{bee['id']}/suggest", json={})
    assert "BREAKS THE GLOSSARY" in provider.calls[0]
