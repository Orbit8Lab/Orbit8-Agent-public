"""The post-editing store: one shared SQLite database for all jobs.

Design: docs/POST_EDITING.md §4. The rules that matter:

* `segments.mt_target` is written once, at session creation, and never
  changed — it is the "before" of every training example.
* `revisions` is append-only: every save that changes something adds a
  row; nothing updates or deletes one (except deleting a whole job).
* Saves use optimistic concurrency: the caller sends the `version` it
  edited from, and a stale one is refused with the current segment, so
  two editors can never silently overwrite each other.

Every public method opens its own short-lived connection: FastAPI runs
sync endpoints on a thread pool, and a connection per call is the
simplest correct way to use SQLite from several threads. Writes take the
lock up front (`BEGIN IMMEDIATE`) so a read-then-write cannot interleave.
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Union

from .source import PRIORS
from .textdiff import edit_distance

SCHEMA_VERSION = 10
LOCK_SECONDS = 120
#: One save cannot claim more than this much editing time — a tab left
#: open over lunch must not become a 2-hour training label.
MAX_TIME_PER_SAVE_MS = 30 * 60 * 1000
MAX_TARGET_CHARS = 20_000

SEGMENT_STATUSES = ("untouched", "draft", "confirmed", "rejected", "removed")
EDITABLE_STATUSES = ("draft", "confirmed", "rejected", "removed")
#: `rejected` = the editor cannot fix it; `removed` (glossary only) = drop
#: the term from the glossary. Both count as decided.
DECIDED_STATUSES = ("confirmed", "rejected", "removed")
#: Bulk confirm (#69): why a segment was left alone, in the order shown.
BULK_SKIPS = {
    "flagged": "have LQA or QA findings (include them to confirm anyway)",
    "high_qa": "have a high-severity QA issue and no note saying why it is fine",
    "conflict": "have a glossary conflict to settle first",
    "empty": "have no translation",
    "rejected": "are marked can't fix",
    "removed": "are marked to be removed",
    "locked": "are open in someone else's editor",
    "not_yours": "are assigned to someone else",
    "under_review": "are under review",
    "changed": "changed since the preview",
}
#: The most segments one bulk action may touch.
BULK_MAX = 5000
BULK_ACTIONS = ("confirm", "remove")
#: How long a session's priors (#175) stand before they are read again.
PRIORS_MAX_AGE = 600.0
#: How a glossary conflict was settled (stage 6 acts on it).
RESOLUTIONS = ("same_term", "separate_term", "not_a_term")
MAX_NOTE_CHARS = 2000
MAX_TERM_CHARS = 200
ORIGINS = ("human", "tm", "ai", "import")
SESSION_OPEN, SESSION_SUBMITTED, SESSION_APPROVED = "open", "submitted", "approved"
#: What a session post-edits: the job's translated strings, or its glossary.
KINDS = ("sentence", "glossary")
ACTIVE_SESSION_STATUSES = (SESSION_OPEN, SESSION_SUBMITTED)
#: Assignment lifecycle (stage 7): open → submitted (under review) →
#: returned (back to the editor) | accepted. Without a reviewer, submit
#: goes straight to accepted.
ASSIGNMENT_STATUSES = ("open", "submitted", "returned", "accepted")
REVIEW_VERDICTS = ("accepted", "returned")
#: How a session's segments can be listed. Sessions made before families
#: existed (and terms added later) have no family_seq: they keep `seq`.
ORDERS = {"file": "seq", "family": "COALESCE(family_seq, seq), seq"}
#: The tables holding a job's post-editing work, parents first (the
#: order rows are put back in when a job comes out of the trash).
JOB_TABLES = ("sessions", "assignments", "segments", "revisions",
              "session_events", "ai_usage", "reviews")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    locale TEXT NOT NULL,
    source_lang TEXT,
    title TEXT,
    scope TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'sentence',
    pivot_lang TEXT,
    status TEXT NOT NULL,
    segment_count INTEGER NOT NULL DEFAULT 0,
    created_by TEXT, created_at TEXT NOT NULL,
    submitted_by TEXT, submitted_at TEXT,
    approved_by TEXT, approved_at TEXT,
    -- stage 6: when an approved session was written back into its job
    written_back_at TEXT, written_back_by TEXT, write_back_json TEXT,
    -- when `prior` of its segments was last read from the job (#175)
    priors_at REAL
);
CREATE INDEX IF NOT EXISTS idx_sessions_job ON sessions(job_id, locale, kind);

CREATE TABLE IF NOT EXISTS segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    uid TEXT NOT NULL,
    keys_json TEXT NOT NULL DEFAULT '[]',
    context TEXT,
    domain TEXT,
    string_type TEXT,
    source TEXT NOT NULL,
    original_source TEXT,
    added INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    resolution TEXT,
    qa_json TEXT NOT NULL DEFAULT '[]',
    family TEXT,
    family_size INTEGER NOT NULL DEFAULT 1,
    family_seq INTEGER,
    assignment_id INTEGER,
    review_status TEXT,
    review_note TEXT,
    mt_target TEXT NOT NULL,
    mtpe_reason TEXT,
    prior TEXT,
    prior_detail TEXT,
    findings_json TEXT NOT NULL DEFAULT '[]',
    target TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'untouched',
    version INTEGER NOT NULL DEFAULT 0,
    lock_by TEXT, lock_until REAL,
    updated_by TEXT, updated_at TEXT,
    time_spent_ms INTEGER NOT NULL DEFAULT 0,
    UNIQUE(session_id, uid)
);
CREATE INDEX IF NOT EXISTS idx_segments_session ON segments(session_id, seq);

CREATE TABLE IF NOT EXISTS revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    segment_id INTEGER NOT NULL REFERENCES segments(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    previous_target TEXT NOT NULL,
    target TEXT NOT NULL,
    status TEXT NOT NULL,
    origin TEXT NOT NULL,
    origin_detail TEXT,
    edit_distance REAL NOT NULL,
    edit_from_mt REAL NOT NULL,
    note TEXT,
    resolution TEXT,
    qa_json TEXT,
    time_spent_ms INTEGER NOT NULL DEFAULT 0,
    by TEXT, at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_revisions_segment ON revisions(segment_id, version);

CREATE TABLE IF NOT EXISTS session_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    by TEXT, at TEXT NOT NULL,
    note TEXT,
    detail TEXT
);

-- Stage 5: AI suggestions. The cache answers an identical request (same
-- model, same prompt) without a model call; usage is what budgets count.
CREATE TABLE IF NOT EXISTS ai_cache (
    key TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    suggestions_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    segment_id INTEGER,
    by TEXT,
    model TEXT NOT NULL,
    tokens INTEGER NOT NULL DEFAULT 0,
    cached INTEGER NOT NULL DEFAULT 0,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_usage_session ON ai_usage(session_id);
CREATE INDEX IF NOT EXISTS idx_ai_usage_by ON ai_usage(by, at);

-- Stage 7: who edits which part of a session, who reviews it, and every
-- review decision (segment level), kept like revisions: append-only.
CREATE TABLE IF NOT EXISTS assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    assignee TEXT NOT NULL,
    reviewer TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    created_by TEXT, created_at TEXT NOT NULL,
    submitted_at TEXT, reviewed_by TEXT, reviewed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_assignments_session ON assignments(session_id);

CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    assignment_id INTEGER,
    segment_id INTEGER,
    verdict TEXT NOT NULL,
    note TEXT,
    by TEXT, at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reviews_session ON reviews(session_id);

CREATE TABLE IF NOT EXISTS tenant_settings (
    tenant_id TEXT PRIMARY KEY,
    allow_training INTEGER NOT NULL DEFAULT 0
);
"""


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """v2 adds session kinds (sentence | glossary), a pivot source language,
    and the original source kept beside a pivot. Existing rows become
    sentence sessions without a pivot — exactly what they were."""
    conn.execute("DROP INDEX IF EXISTS idx_sessions_job")
    conn.execute("ALTER TABLE sessions ADD COLUMN kind TEXT NOT NULL "
                 "DEFAULT 'sentence'")
    conn.execute("ALTER TABLE sessions ADD COLUMN pivot_lang TEXT")
    conn.execute("ALTER TABLE segments ADD COLUMN original_source TEXT")


def _migrate_v2_to_v3(conn: sqlite3.Connection) -> None:
    """v3: editor notes and conflict resolutions (on segments and in the
    revision trail), and terms added during a glossary session."""
    _add_columns(conn, (
        ("segments", "added", "INTEGER NOT NULL DEFAULT 0"),
        ("segments", "note", "TEXT"), ("segments", "resolution", "TEXT"),
        ("revisions", "note", "TEXT"), ("revisions", "resolution", "TEXT")))


def _add_columns(conn: sqlite3.Connection, columns) -> None:
    for table, column, decl in columns:
        # A table missing here is created in full by the schema step that
        # runs right after; only existing tables need the column, and a
        # column already there (a partly-migrated file) is left alone.
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type = "
                              "'table' AND name = ?", (table,)).fetchone()
        if not exists:
            continue
        present = {row[1] for row in
                   conn.execute(f"PRAGMA table_info({table})")}
        if column not in present:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


# --------------------------------------------------------------- errors

#: One assignment id, several (a contractor's), or None for any.
AssignmentFilter = Union[int, List[int], None]


class PEError(Exception):
    """Base for refusals the API maps to HTTP statuses."""


class NotFound(PEError):
    pass


class Conflict(PEError):
    """The request is valid but the state does not allow it (HTTP 409).
    `current` carries the up-to-date segment on a stale save."""

    def __init__(self, message: str, *, current: Optional[dict] = None,
                 detail: Optional[dict] = None):
        super().__init__(message)
        self.current = current
        self.detail = detail or {}


class Locked(PEError):
    """Another editor holds this segment's lock (HTTP 423)."""

    def __init__(self, holder: str, until: float):
        super().__init__(f"{holder} is editing this segment")
        self.holder = holder
        self.until = until


class Invalid(PEError):
    """Malformed input (HTTP 400)."""


def default_db_path(jobs_root: Path) -> Path:
    """Where the shared post-editing database lives: `$ORBIT8_PE_DB`, else
    `pe/pe.db` beside the jobs root (on Fly, /data/pe/pe.db)."""
    import os
    configured = os.environ.get("ORBIT8_PE_DB")
    return Path(configured) if configured else (
        Path(jobs_root).resolve().parent / "pe" / "pe.db")


def unsubmitted_work(db_path: Path, job_id: str) -> List[dict]:
    """Sentence sessions of a job holding decided segments that have not
    been written back yet (open or submitted, not approved).

    Read-only and import-light on purpose: the job controller asks this
    before G3 (#81), and approving G3 over such a session accepts the
    machine translations while the human edits sit unapplied.
    """
    path = Path(db_path)
    if not path.exists():
        return []
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT s.id, s.locale, s.title, s.status, COUNT(g.id) "
            "FROM sessions s JOIN segments g ON g.session_id = s.id "
            "WHERE s.job_id = ? AND s.kind = 'sentence' "
            f"AND s.status IN ({','.join('?' * len(ACTIVE_SESSION_STATUSES))}) "
            f"AND g.status IN ({','.join('?' * len(DECIDED_STATUSES))}) "
            "GROUP BY s.id", (job_id, *ACTIVE_SESSION_STATUSES,
                              *DECIDED_STATUSES)).fetchall()
    except sqlite3.OperationalError:          # an older or foreign schema
        return []
    finally:
        conn.close()
    return [{"session_id": r[0], "locale": r[1], "title": r[2],
             "status": r[3], "decided": r[4]} for r in rows]


class Forbidden(PEError):
    """Not this user's to do: another person's assignment, or a lead's
    action (HTTP 403)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- store

class PEStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"{self.path} has schema v{version}, newer than this "
                    f"code (v{SCHEMA_VERSION}) — refusing to touch it")
            if version == 1:
                _migrate_v1_to_v2(conn)
                version = 2
            if version == 2:
                _migrate_v2_to_v3(conn)
                version = 3
            if version == 3:
                _add_columns(conn, (
                    ("segments", "qa_json", "TEXT NOT NULL DEFAULT '[]'"),
                    ("revisions", "qa_json", "TEXT")))
                version = 4
            if version == 4:
                # Older sessions have no families: they list in file order.
                _add_columns(conn, (
                    ("segments", "family", "TEXT"),
                    ("segments", "family_size", "INTEGER NOT NULL DEFAULT 1"),
                    ("segments", "family_seq", "INTEGER")))
                version = 5
            if version in (5, 6):
                # v6 only added tables (created below). v7: write-back.
                _add_columns(conn, (
                    ("sessions", "written_back_at", "TEXT"),
                    ("sessions", "written_back_by", "TEXT"),
                    ("sessions", "write_back_json", "TEXT")))
                version = 7
            if version == 7:
                # v8: assignments and review (tables created below).
                _add_columns(conn, (
                    ("segments", "assignment_id", "INTEGER"),
                    ("segments", "review_status", "TEXT"),
                    ("segments", "review_note", "TEXT")))
                version = 8
            if version == 8:
                # v9: where each translation came from before the session
                # (#175). NULL = not known yet: filled on the next listing.
                _add_columns(conn, (
                    ("segments", "prior", "TEXT"),
                    ("segments", "prior_detail", "TEXT")))
                version = 9
            if version == 9:
                # v10: when the priors were last read, so they follow the
                # job (a TM or client glossary added after the session).
                _add_columns(conn, (("sessions", "priors_at", "REAL"),))
            conn.executescript(_SCHEMA)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """One write transaction, holding the database lock from the start."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    # ------------------------------------------------------------ sessions

    def create_session(self, *, tenant_id: str, job_id: str, locale: str,
                       source_lang: Optional[str], scope: str,
                       segments: List[dict], by: Optional[str],
                       title: Optional[str] = None, kind: str = "sentence",
                       pivot_lang: Optional[str] = None) -> dict:
        """`source_lang` is the job's original source language; `pivot_lang`,
        when set, is the language editors read as the source instead (each
        segment then keeps the original in `original_source`)."""
        if not segments:
            raise Invalid("a session needs at least one segment")
        if kind not in KINDS:
            raise Invalid(f"kind must be one of {', '.join(KINDS)}")
        session_id = uuid.uuid4().hex
        now = _now()
        with self._write() as conn:
            # Several sessions may cover the same job + language + kind at
            # once (two vendors, a second pass). They never overwrite each
            # other: each keeps its own snapshot, and write-back skips a
            # string or term the job changed after that snapshot — so of
            # two sessions editing one string, the first approved wins and
            # the other's edit is reported as skipped.
            pair = f"{pivot_lang or source_lang or '?'}→{locale}"
            conn.execute(
                "INSERT INTO sessions (id, tenant_id, job_id, locale, "
                "source_lang, title, scope, kind, pivot_lang, status, "
                "segment_count, created_by, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (session_id, tenant_id, job_id, locale, source_lang,
                 title or f"{job_id} · {kind} · {pair}", scope, kind,
                 pivot_lang, SESSION_OPEN, len(segments), by, now))
            conn.executemany(
                "INSERT INTO segments (session_id, seq, uid, keys_json, "
                "context, domain, string_type, source, original_source, "
                "mt_target, mtpe_reason, findings_json, target, family, "
                "family_size, family_seq, prior, prior_detail) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(session_id, seq, s["uid"],
                  json.dumps(s.get("keys") or [], ensure_ascii=False),
                  s.get("context"), s.get("domain"), s.get("string_type"),
                  s["source"], s.get("original_source"), s["mt_target"],
                  s.get("mtpe_reason"),
                  json.dumps(s.get("findings") or [], ensure_ascii=False),
                  s["mt_target"], s.get("family"),
                  s.get("family_size") or 1, s.get("family_seq"),
                  s.get("prior") or "", s.get("prior_detail"))
                 for seq, s in enumerate(segments)])
            self._event(conn, session_id, "created", by,
                        detail={"scope": scope, "kind": kind,
                                "pivot_lang": pivot_lang,
                                "segments": len(segments)})
        return self.session(session_id)

    def session(self, session_id: str) -> dict:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE id = ?",
                               (session_id,)).fetchone()
            if row is None:
                raise NotFound(f"no post-editing session {session_id}")
            return self._session_out(conn, row)

    def sessions_for_job(self, job_id: str) -> List[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sessions WHERE job_id = ? "
                "ORDER BY created_at DESC", (job_id,)).fetchall()
            return [self._session_out(conn, r) for r in rows]

    def tenant_of(self, kind: str, ident) -> Optional[str]:
        """The organization owning a session, segment or assignment (kind
        is the path parameter: session_id, segment_id, assignment_id), or
        None when there is no such thing. For the HTTP tenant guard."""
        queries = {
            "session_id": "SELECT tenant_id FROM sessions WHERE id = ?",
            "segment_id": "SELECT s.tenant_id FROM segments g JOIN sessions "
                          "s ON s.id = g.session_id WHERE g.id = ?",
            "assignment_id": "SELECT s.tenant_id FROM assignments a JOIN "
                             "sessions s ON s.id = a.session_id "
                             "WHERE a.id = ?",
        }
        if kind != "session_id":
            try:
                ident = int(ident)
            except (TypeError, ValueError):
                return None
        with self._connect() as conn:
            row = conn.execute(queries[kind], (ident,)).fetchone()
        return row[0] if row else None

    def work_of(self, username: str) -> List[dict]:
        """Every assignment `username` edits or reviews, with its session:
        all a contractor account may open (#154)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM assignments WHERE assignee = ? COLLATE NOCASE "
                "OR reviewer = ? COLLATE NOCASE ORDER BY id",
                (username, username)).fetchall()
            return [self._assignment_out(conn, r) for r in rows]

    def segment_assignment(self, segment_id) -> Optional[int]:
        """The assignment a segment belongs to, or None."""
        try:
            segment_id = int(segment_id)
        except (TypeError, ValueError):
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT assignment_id FROM segments WHERE "
                               "id = ?", (segment_id,)).fetchone()
        return row[0] if row else None

    def move_job(self, job_id: str, tenant_id: str) -> int:
        """File a job's sessions under another organization (the job itself
        moved with it). Returns how many sessions moved."""
        with self._write() as conn:
            return conn.execute("UPDATE sessions SET tenant_id = ? WHERE "
                                "job_id = ?", (tenant_id, job_id)).rowcount

    def file_sessions(self, prefix: str) -> List[dict]:
        """Standalone sessions made from an uploaded file (no job)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sessions WHERE job_id LIKE ? "
                "ORDER BY created_at DESC", (prefix + "%",)).fetchall()
            return [self._session_out(conn, r) for r in rows]

    def submit(self, session_id: str, *, by: Optional[str]) -> dict:
        with self._write() as conn:
            row = self._session_row(conn, session_id)
            self._require_status(row, SESSION_OPEN, "submit")
            marks = ",".join("?" * len(DECIDED_STATUSES))
            undecided = conn.execute(
                f"SELECT status, COUNT(*) n FROM segments WHERE "
                f"session_id = ? AND status NOT IN ({marks}) GROUP BY status",
                (session_id, *DECIDED_STATUSES)).fetchall()
            if undecided:
                counts = {r["status"]: r["n"] for r in undecided}
                total = sum(counts.values())
                raise Conflict(
                    f"{total} segment(s) are not decided yet",
                    detail={"undecided": counts})
            pending = conn.execute(
                "SELECT name, status FROM assignments WHERE session_id = ? "
                "AND status != 'accepted' ORDER BY id",
                (session_id,)).fetchall()
            if pending:
                raise Conflict(
                    f"{len(pending)} assignment(s) are not accepted yet: "
                    + ", ".join(f"{r['name']} ({r['status']})"
                                for r in pending),
                    detail={"assignments": {r["name"]: r["status"]
                                            for r in pending}})
            conn.execute(
                "UPDATE sessions SET status = ?, submitted_by = ?, "
                "submitted_at = ? WHERE id = ?",
                (SESSION_SUBMITTED, by, _now(), session_id))
            self._event(conn, session_id, "submitted", by)
        return self.session(session_id)

    def approve(self, session_id: str, *, by: Optional[str],
                note: Optional[str] = None) -> dict:
        with self._write() as conn:
            row = self._session_row(conn, session_id)
            self._require_status(row, SESSION_SUBMITTED, "approve")
            conn.execute(
                "UPDATE sessions SET status = ?, approved_by = ?, "
                "approved_at = ? WHERE id = ?",
                (SESSION_APPROVED, by, _now(), session_id))
            self._event(conn, session_id, "approved", by, note=note)
        return self.session(session_id)

    def decided(self, session_id: str) -> List[dict]:
        """Every decided segment of a session, in file order — what an
        approved session writes back into its job (stage 6). `snapshot` is
        the job's target when the session was created."""
        with self._connect() as conn:
            self._session_row(conn, session_id)
            marks = ",".join("?" * len(DECIDED_STATUSES))
            rows = conn.execute(
                f"SELECT * FROM segments WHERE session_id = ? AND status IN "
                f"({marks}) ORDER BY seq",
                (session_id, *DECIDED_STATUSES)).fetchall()
        out = []
        for row in rows:
            seg = self._segment_out(row)
            out.append({
                "uid": seg["uid"], "status": seg["status"],
                "target": seg["target"], "snapshot": seg["mt_target"],
                "source": seg["original_source"] or seg["source"],
                "note": seg["note"], "resolution": seg["resolution"],
                "added": seg["added"], "type": seg["domain"],
                "context": seg["context"],
                # glossary segments: the term itself is the source
                "term": seg["source"]})
        return out

    def mark_written_back(self, session_id: str, *, by: Optional[str],
                          result: dict) -> dict:
        with self._write() as conn:
            row = self._session_row(conn, session_id)
            self._require_status(row, SESSION_APPROVED, "write back")
            conn.execute(
                "UPDATE sessions SET written_back_at = ?, written_back_by = ?,"
                " write_back_json = ? WHERE id = ?",
                (_now(), by, json.dumps(result, ensure_ascii=False),
                 session_id))
            self._event(conn, session_id, "written_back", by, detail=result)
        return self.session(session_id)

    def send_back(self, session_id: str, *, by: Optional[str],
                  note: str) -> dict:
        if not (note or "").strip():
            raise Invalid("say why the session is sent back")
        with self._write() as conn:
            row = self._session_row(conn, session_id)
            self._require_status(row, SESSION_SUBMITTED, "send back")
            conn.execute(
                "UPDATE sessions SET status = ?, submitted_by = NULL, "
                "submitted_at = NULL WHERE id = ?", (SESSION_OPEN, session_id))
            self._event(conn, session_id, "sent_back", by, note=note.strip())
        return self.session(session_id)

    def events(self, session_id: str) -> List[dict]:
        with self._connect() as conn:
            self._session_row(conn, session_id)
            return [self._event_out(r) for r in conn.execute(
                "SELECT * FROM session_events WHERE session_id = ? "
                "ORDER BY id", (session_id,)).fetchall()]

    # ------------------------------------------------------------ segments

    @staticmethod
    def _segment_filter(session_id: str, *,
                        statuses: Optional[List[str]] = None,
                        query: Optional[str] = None,
                        has_findings: bool = False,
                        assignment_id: AssignmentFilter = None,
                        priors: Optional[List[str]] = None):
        """The WHERE clause and parameters shared by listing segments and
        acting on every segment that matches a filter. `priors`: where the
        translation came from (#175); "none" = translated for this job."""
        where, params = ["session_id = ?"], [session_id]
        if priors:
            bad = [p for p in priors if p not in (*PRIORS, "none")]
            if bad:
                raise Invalid(f"unknown earlier source {', '.join(bad)}")
            named = [p for p in priors if p != "none"]
            parts = ([f"prior IN ({','.join('?' * len(named))})"]
                     if named else [])
            if "none" in priors:
                parts.append("COALESCE(prior, '') = ''")
            where.append("(" + " OR ".join(parts) + ")")
            params += named
        if has_findings:
            where.append("findings_json != '[]'")
        if isinstance(assignment_id, (list, tuple, set, frozenset)):
            ids = sorted({int(i) for i in assignment_id})
            # No assignments = no segments (a contractor with none here).
            where.append(f"assignment_id IN ({','.join('?' * len(ids))})"
                         if ids else "1 = 0")
            params += ids
        elif assignment_id is not None:
            where.append("assignment_id = ?")
            params.append(assignment_id)
        if statuses:
            bad = [s for s in statuses if s not in SEGMENT_STATUSES]
            if bad:
                raise Invalid(f"unknown status {', '.join(bad)}")
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            params += statuses
        if query:
            where.append("(source LIKE ? ESCAPE '\\' OR target LIKE ? "
                         "ESCAPE '\\' OR keys_json LIKE ? ESCAPE '\\')")
            like = "%" + (query.replace("\\", "\\\\").replace("%", "\\%")
                          .replace("_", "\\_")) + "%"
            params += [like, like, like]
        return " AND ".join(where), params

    def segments(self, session_id: str, *,
                 statuses: Optional[List[str]] = None,
                 query: Optional[str] = None, offset: int = 0,
                 limit: int = 100, has_findings: bool = False,
                 order: str = "file",
                 assignment_id: AssignmentFilter = None,
                 priors: Optional[List[str]] = None) -> dict:
        """`order`: file (as in the job) | family (similar strings next to
        each other, from where the first of them appears)."""
        if order not in ORDERS:
            raise Invalid(f"order must be one of {', '.join(ORDERS)}")
        offset, limit = max(0, offset), max(1, min(limit, 500))
        clause, params = self._segment_filter(
            session_id, statuses=statuses, query=query,
            has_findings=has_findings, assignment_id=assignment_id,
            priors=priors)
        with self._connect() as conn:
            self._session_row(conn, session_id)
            total = conn.execute(f"SELECT COUNT(*) FROM segments WHERE "
                                 f"{clause}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM segments WHERE {clause} ORDER BY "
                f"{ORDERS[order]} "
                f"LIMIT ? OFFSET ?", [*params, limit, offset]).fetchall()
            by_prior = dict(conn.execute(
                "SELECT COALESCE(prior, ''), COUNT(*) FROM segments WHERE "
                "session_id = ? GROUP BY 1", (session_id,)).fetchall())
        return {"total": total, "offset": offset, "limit": limit,
                "items": [self._segment_out(r) for r in rows],
                # the whole session's, for the filter: {prior: count}
                "priors": {p: by_prior[p] for p in PRIORS if by_prior.get(p)}}

    def needs_priors(self, session_id: str, max_age: float = PRIORS_MAX_AGE
                     ) -> bool:
        """Whether a session's priors (#175) should be read from the job
        again: never read (a session from before them), some unknown, or
        read more than `max_age` seconds ago — a TM or client glossary
        added after the session changes them."""
        with self._connect() as conn:
            row = self._session_row(conn, session_id)
            at = row["priors_at"] if "priors_at" in row.keys() else None
            if at is None or time.time() - at > max_age:
                return True
            return conn.execute(
                "SELECT 1 FROM segments WHERE session_id = ? AND prior IS "
                "NULL LIMIT 1", (session_id,)).fetchone() is not None

    def fill_priors(self, session_id: str, by_uid: Dict[str, tuple]) -> int:
        """Set every segment's `prior` from {uid: (prior, detail)}; a uid not
        there was translated for this job (""), and a term added during
        the session has none. Returns how many changed."""
        with self._write() as conn:
            rows = conn.execute(
                "SELECT id, uid, added, prior, prior_detail FROM segments "
                "WHERE session_id = ?", (session_id,)).fetchall()
            changes = []
            for r in rows:
                prior, detail = (("", None) if r["added"]
                                 else by_uid.get(r["uid"]) or ("", None))
                if (r["prior"], r["prior_detail"]) != (prior or "", detail):
                    changes.append((prior or "", detail, r["id"]))
            conn.executemany("UPDATE segments SET prior = ?, prior_detail = ? "
                             "WHERE id = ?", changes)
            conn.execute("UPDATE sessions SET priors_at = ? WHERE id = ?",
                         (time.time(), session_id))
        return len(changes)

    def matching(self, session_id: str, *,
                 segment_ids: Optional[List[int]] = None,
                 statuses: Optional[List[str]] = None,
                 query: Optional[str] = None, has_findings: bool = False,
                 assignment_id: AssignmentFilter = None,
                 priors: Optional[List[str]] = None,
                 cap: int = 0) -> List[dict]:
        """Every segment of the session matching the filter (or among
        `segment_ids`), in file order — what a bulk action works on.
        `cap` > 0 refuses more than that many."""
        clause, params = self._segment_filter(
            session_id, statuses=statuses, query=query,
            has_findings=has_findings, assignment_id=assignment_id,
            priors=priors)
        if segment_ids is not None:
            ids = sorted({int(i) for i in segment_ids})
            if not ids:
                return []
            clause += f" AND id IN ({','.join('?' * len(ids))})"
            params = [*params, *ids]
        with self._connect() as conn:
            self._session_row(conn, session_id)
            rows = conn.execute(f"SELECT * FROM segments WHERE {clause} "
                                f"ORDER BY seq", params).fetchall()
        if cap and len(rows) > cap:
            raise Invalid(f"{len(rows):,} segments match; act on at most "
                          f"{cap:,} at once (narrow the filter)")
        return [self._segment_out(r) for r in rows]

    def segment(self, segment_id: int) -> dict:
        with self._connect() as conn:
            return self._segment_out(self._segment_row(conn, segment_id))

    def revisions(self, segment_id: int) -> List[dict]:
        with self._connect() as conn:
            self._segment_row(conn, segment_id)
            return [self._revision_out(r) for r in conn.execute(
                "SELECT * FROM revisions WHERE segment_id = ? ORDER BY "
                "version", (segment_id,)).fetchall()]

    def confirmed_pairs(self, job_id: str, locale: str, *,
                        exclude_segment: Optional[int] = None) -> List[dict]:
        """Every sentence confirmed in this job's sessions for `locale`
        (open, submitted or approved), keyed by the job's ORIGINAL source —
        what TM suggestions match against before stage 6 writes them to
        the job TM."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT s.id, COALESCE(s.original_source, s.source) source, "
                "s.target, s.updated_by, s.updated_at FROM segments s "
                "JOIN sessions x ON x.id = s.session_id "
                "WHERE x.job_id = ? AND x.locale = ? AND x.kind = 'sentence' "
                "AND s.status = 'confirmed' AND s.id != ?",
                (job_id, locale, exclude_segment or -1)).fetchall()
        return [{"source": r["source"], "target": r["target"],
                 "origin": "pe", "by": r["updated_by"],
                 "at": r["updated_at"], "segment_id": r["id"]}
                for r in rows]

    def save(self, segment_id: int, *, target: str, status: str,
             base_version: int, by: Optional[str], origin: str = "human",
             origin_detail: Optional[dict] = None,
             time_spent_ms: int = 0, note: Optional[str] = None,
             resolution: Optional[str] = None,
             qa: Optional[List[dict]] = None, lead: bool = True) -> dict:
        """`note` / `resolution`: None keeps the current value, "" clears it.
        `qa`: the deterministic QA findings for `target`, computed by the
        caller (the store knows no glossary); stored on the segment and the
        revision. A HIGH finding blocks `confirmed` unless there is a note
        saying why it is fine."""
        if status not in EDITABLE_STATUSES:
            raise Invalid(f"status must be one of {', '.join(EDITABLE_STATUSES)}")
        if note is not None and len(note) > MAX_NOTE_CHARS:
            raise Invalid(f"a note is at most {MAX_NOTE_CHARS} characters")
        if resolution not in (None, "", *RESOLUTIONS):
            raise Invalid(f"resolution must be one of {', '.join(RESOLUTIONS)}")
        if origin not in ORIGINS:
            raise Invalid(f"origin must be one of {', '.join(ORIGINS)}")
        if not isinstance(target, str) or len(target) > MAX_TARGET_CHARS:
            raise Invalid(f"target must be text of at most "
                          f"{MAX_TARGET_CHARS} characters")
        if status == "confirmed" and not target.strip():
            raise Invalid("an empty translation cannot be confirmed")
        spent = max(0, min(int(time_spent_ms or 0), MAX_TIME_PER_SAVE_MS))
        now_ts, now = time.time(), _now()
        with self._write() as conn:
            row = self._segment_row(conn, segment_id)
            session = self._session_row(conn, row["session_id"])
            self._save_row(conn, row, session, target=target, status=status,
                           base_version=base_version, by=by, origin=origin,
                           origin_detail=origin_detail, spent=spent,
                           note=note, resolution=resolution, qa=qa,
                           lead=lead, now=now, now_ts=now_ts)
            row = self._segment_row(conn, segment_id)
        return self._segment_out(row)

    def _save_row(self, conn, row, session, *, target: str, status: str,
                  base_version: int, by: Optional[str], origin: str,
                  origin_detail: Optional[dict], spent: int,
                  note: Optional[str], resolution: Optional[str],
                  qa: Optional[List[dict]], lead: bool, now: str,
                  now_ts: float) -> None:
        """One save inside the caller's write transaction: every refusal is
        raised before anything is written, so a caller acting on many
        segments can skip one and carry on."""
        segment_id = row["id"]
        if session["status"] != SESSION_OPEN:
            raise Conflict(f"the session is {session['status']}; "
                           f"segments can only change while it is open")
        assignment = self._editable_assignment(conn, row, by, lead)
        if self._held_by_other(row, by or "anonymous", assignment, now_ts):
            raise Locked(row["lock_by"], row["lock_until"])
        if row["version"] != base_version:
            raise Conflict(
                "this segment was saved by someone else since you "
                "opened it", current=self._segment_out(row))
        glossary = session["kind"] == "glossary"
        new_note = (row["note"] if note is None
                    else (note.strip() or None))
        new_resolution = (row["resolution"] if resolution is None
                          else (resolution or None))
        if not glossary and (status == "removed" or new_resolution):
            raise Invalid("removing a term and conflict resolutions "
                          "apply to glossary sessions only")
        conflicted = any(f.get("bug_type") == "glossary_conflict"
                         for f in json.loads(row["findings_json"] or "[]"))
        if status == "confirmed" and conflicted and not new_resolution:
            raise Invalid("this term has a glossary conflict — choose "
                          "same term, separate term or not a term "
                          "before confirming")
        if (status == "confirmed" and qa
                and any(f.get("severity") == "high" for f in qa)
                and not new_note):
            raise Invalid("QA found a high-severity issue — fix it, or "
                          "add a note explaining why it is fine, before "
                          "confirming")
        qa_json = (json.dumps(qa, ensure_ascii=False) if qa is not None
                   else row["qa_json"])
        if (row["target"] == target and row["status"] == status
                and row["note"] == new_note
                and row["resolution"] == new_resolution):
            # An autosave with nothing new: keep the time, not a row.
            conn.execute("UPDATE segments SET time_spent_ms = "
                         "time_spent_ms + ?, qa_json = ? WHERE id = ?",
                         (spent, qa_json, segment_id))
        else:
            version = row["version"] + 1
            conn.execute(
                "UPDATE segments SET target = ?, status = ?, version = ?, "
                "note = ?, resolution = ?, qa_json = ?, updated_by = ?, "
                "updated_at = ?, time_spent_ms = time_spent_ms + ? "
                "WHERE id = ?",
                (target, status, version, new_note, new_resolution,
                 qa_json, by, now, spent, segment_id))
            if row["review_status"] == "accepted":
                # Changed after a reviewer accepted it: that review no
                # longer covers this text.
                conn.execute("UPDATE segments SET review_status = NULL "
                             "WHERE id = ?", (segment_id,))
            if assignment is not None and assignment["status"] == "accepted":
                conn.execute("UPDATE assignments SET status = 'open' "
                             "WHERE id = ?", (assignment["id"],))
            conn.execute(
                "INSERT INTO revisions (segment_id, session_id, version, "
                "previous_target, target, status, origin, origin_detail, "
                "edit_distance, edit_from_mt, note, resolution, qa_json, "
                "time_spent_ms, by, at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (segment_id, row["session_id"], version, row["target"],
                 target, status, origin,
                 json.dumps(origin_detail, ensure_ascii=False)
                 if origin_detail else None,
                 edit_distance(row["target"], target),
                 edit_distance(row["mt_target"], target), new_note,
                 new_resolution, qa_json, spent, by, now))

    def bulk_confirm(self, session_id: str, items: List[dict], *,
                     by: Optional[str], lead: bool = True,
                     include_flagged: bool = False,
                     dry_run: bool = True,
                     scope: Optional[dict] = None,
                     action: str = "confirm") -> dict:
        """Confirm many segments as they stand (#69) — or, with action
        "remove" (glossary sessions, #176), mark many terms to be removed
        from the glossary. `items`: [{id,
        version, qa}] — the version each was read at and the QA of its
        current target, computed by the caller. Each confirmed segment
        gets its own revision (origin human, origin_detail {"bulk": true});
        the action as a whole is one `bulk_confirmed` event listing them.

        Segments with findings are skipped unless `include_flagged`; the
        rest of the single-save rules (lock, assignment, high QA, glossary
        conflict, empty target) skip a segment instead of failing the lot.
        `dry_run` changes nothing and reports what would happen."""
        if action not in BULK_ACTIONS:
            raise Invalid(f"action is one of {', '.join(BULK_ACTIONS)}")
        if len(items) > BULK_MAX:
            raise Invalid(f"act on at most {BULK_MAX:,} segments at once")
        remove = action == "remove"
        goal = "removed" if remove else "confirmed"
        now_ts, now = time.time(), _now()
        skipped: Dict[str, List[int]] = {}
        done: List[int] = []
        #: What a preview would confirm, at the version it read: sent back
        #: as `expect`, so the confirm acts on exactly what was shown.
        versions: Dict[str, int] = {}
        already = 0
        opener = self._connect if dry_run else self._write
        with opener() as conn:
            session = self._session_row(conn, session_id)
            self._require_status(session, SESSION_OPEN,
                                 "remove terms of" if remove
                                 else "confirm segments of")
            if remove and session["kind"] != "glossary":
                raise Invalid("only glossary terms can be removed; a "
                              "string's place in the delivery is the "
                              "client's call (raise a query)")
            for item in items:
                row = self._segment_row(conn, int(item["id"]))
                if row["session_id"] != session_id:
                    raise Invalid(f"segment {row['id']} is not in this "
                                  f"session")
                qa = item.get("qa") or []
                findings = json.loads(row["findings_json"] or "[]")
                reason = None
                if row["version"] != item.get("version", row["version"]):
                    reason = "changed"
                elif row["status"] == goal:
                    already += 1
                    continue
                elif remove:
                    reason = self._bulk_lock_reason(conn, row, by, lead,
                                                    now_ts)
                elif row["status"] in ("rejected", "removed"):
                    reason = row["status"]
                elif not (row["target"] or "").strip():
                    reason = "empty"
                elif (any(f.get("bug_type") == "glossary_conflict"
                          for f in findings) and not row["resolution"]):
                    reason = "conflict"
                elif (any(f.get("severity") == "high" for f in qa)
                      and not row["note"]):
                    reason = "high_qa"
                elif (findings or qa) and not include_flagged:
                    reason = "flagged"
                else:
                    reason = self._bulk_lock_reason(conn, row, by, lead,
                                                    now_ts)
                if reason is None and not dry_run:
                    try:
                        self._save_row(
                            conn, row, session, target=row["target"],
                            status=goal, base_version=row["version"],
                            by=by, origin="human",
                            origin_detail={"bulk": True}, spent=0, note=None,
                            resolution=None, qa=[] if remove else qa,
                            lead=lead, now=now, now_ts=now_ts)
                    except Locked:
                        reason = "locked"
                    except (Conflict, Invalid, Forbidden):
                        reason = "changed"
                if reason is None:
                    done.append(row["id"])
                    versions[str(row["id"])] = row["version"]
                else:
                    skipped.setdefault(reason, []).append(row["seq"] + 1)
            if done and not dry_run:
                self._event(conn, session_id, f"bulk_{goal}", by, detail={
                    "count": len(done), "segment_ids": done,
                    "skipped": {k: len(v) for k, v in skipped.items()},
                    "include_flagged": include_flagged,
                    "scope": scope or {}})
        return {
            "dry_run": dry_run, "action": action, "considered": len(items),
            # how many were (or would be) confirmed — or removed
            "confirmed": len(done), "segment_ids": done, "versions": versions,
            "already": already,
            "skipped": [{"reason": k, "label": BULK_SKIPS[k],
                         "count": len(skipped[k]), "rows": skipped[k][:20]}
                        for k in BULK_SKIPS if k in skipped]}

    def _bulk_lock_reason(self, conn, row, by: Optional[str], lead: bool,
                          now_ts: float) -> Optional[str]:
        """Why a bulk action must leave this segment alone: someone else
        holds it, it is not the caller's, or it is under review."""
        if (row["lock_by"] and row["lock_by"] != (by or "anonymous")
                and (row["lock_until"] or 0) > now_ts):
            return "locked"
        try:
            self._editable_assignment(conn, row, by, lead)
        except Forbidden:
            return "not_yours"
        except Conflict:
            return "under_review"
        return None

    def add_term(self, session_id: str, *, term: str, target: str,
                 term_type: str = "other", context: Optional[str] = None,
                 note: Optional[str] = None, by: Optional[str]) -> dict:
        """Add a term to an open glossary session — e.g. a conflict settled
        as "separate term" ("Sacred Flute" beside "Flute"). It starts as a
        draft with its first revision; stage 6 adds it to the glossary."""
        term, target = (term or "").strip(), (target or "").strip()
        if not term or len(term) > MAX_TERM_CHARS:
            raise Invalid(f"a term is 1–{MAX_TERM_CHARS} characters")
        if not target:
            raise Invalid("give the new term a translation")
        if note is not None and len(note) > MAX_NOTE_CHARS:
            raise Invalid(f"a note is at most {MAX_NOTE_CHARS} characters")
        now = _now()
        with self._write() as conn:
            session = self._session_row(conn, session_id)
            if session["kind"] != "glossary":
                raise Invalid("terms can only be added to glossary sessions")
            self._require_status(session, SESSION_OPEN, "add a term to")
            clash = conn.execute(
                "SELECT seq FROM segments WHERE session_id = ? AND "
                "(lower(uid) = lower(?) OR lower(source) = lower(?) OR "
                "lower(COALESCE(original_source, '')) = lower(?))",
                (session_id, f"term:{term}", term, term)).fetchone()
            if clash:
                raise Conflict(f"{term!r} is already in this session "
                               f"(row {clash['seq'] + 1})")
            seq = conn.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM "
                               "segments WHERE session_id = ?",
                               (session_id,)).fetchone()[0]
            clean_note = (note or "").strip() or None
            cur = conn.execute(
                "INSERT INTO segments (session_id, seq, uid, keys_json, "
                "context, domain, string_type, source, mt_target, "
                "mtpe_reason, target, status, version, added, note, "
                "updated_by, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (session_id, seq, f"term:{term}",
                 json.dumps([term], ensure_ascii=False), context,
                 term_type or "other", "term", term, "", "added_term",
                 target, "draft", 1, 1, clean_note, by, now))
            segment_id = cur.lastrowid
            conn.execute(
                "INSERT INTO revisions (segment_id, session_id, version, "
                "previous_target, target, status, origin, edit_distance, "
                "edit_from_mt, note, time_spent_ms, by, at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (segment_id, session_id, 1, "", target, "draft", "human",
                 1.0, 1.0, clean_note, 0, by, now))
            conn.execute("UPDATE sessions SET segment_count = segment_count "
                         "+ 1 WHERE id = ?", (session_id,))
            self._event(conn, session_id, "term_added", by,
                        detail={"term": term, "segment_id": segment_id})
            row = self._segment_row(conn, segment_id)
        return self._segment_out(row)

    def lock(self, segment_id: int, *, by: Optional[str],
             lead: bool = True) -> dict:
        """Take or renew the soft lock. Re-locking your own lock extends it;
        an expired lock can be taken by anyone allowed to edit it.

        A segment in someone's assignment is locked only by that person:
        a lead who opens it to look must not shut its editor out. The
        lead gets the segment back unlocked (Locked if the assignee has it
        open), and the assignee takes over any lock someone else holds."""
        holder = by or "anonymous"
        now_ts = time.time()
        with self._write() as conn:
            row = self._segment_row(conn, segment_id)
            assignment = self._editable_assignment(conn, row, by, lead)
            if self._held_by_other(row, holder, assignment, now_ts):
                raise Locked(row["lock_by"], row["lock_until"])
            if assignment is not None and assignment["assignee"] != holder:
                return self._segment_out(row)
            conn.execute("UPDATE segments SET lock_by = ?, lock_until = ? "
                         "WHERE id = ?",
                         (holder, now_ts + LOCK_SECONDS, segment_id))
            row = self._segment_row(conn, segment_id)
        return self._segment_out(row)

    def unlock(self, segment_id: int, *, by: Optional[str]) -> dict:
        """Release your own lock; someone else's is left alone."""
        with self._write() as conn:
            row = self._segment_row(conn, segment_id)
            if row["lock_by"] == (by or "anonymous"):
                conn.execute("UPDATE segments SET lock_by = NULL, "
                             "lock_until = NULL WHERE id = ?", (segment_id,))
                row = self._segment_row(conn, segment_id)
        return self._segment_out(row)

    # --------------------------------------------------------- lifecycle

    @staticmethod
    def _held_by_other(row, holder: str, assignment, now_ts: float) -> bool:
        """Someone else's live lock stands in `holder`'s way — unless
        `holder` is the segment's assignee and the lock is not theirs to
        hold (a lead's, from before only assignees locked)."""
        if not row["lock_by"] or row["lock_by"] == holder \
                or (row["lock_until"] or 0) <= now_ts:
            return False
        return not (assignment is not None
                    and assignment["assignee"] == holder)

    # ------------------------------------------- assignments (stage 7)

    def _editable_assignment(self, conn, row, by: Optional[str],
                             lead: bool) -> Optional[sqlite3.Row]:
        """The segment's assignment, after checking `by` may edit it: only
        its assignee (or a lead), and nobody while it is under review."""
        if row["assignment_id"] is None:
            return None
        assignment = conn.execute("SELECT * FROM assignments WHERE id = ?",
                                  (row["assignment_id"],)).fetchone()
        if assignment is None:
            return None
        if assignment["status"] == "submitted":
            raise Conflict(f"{assignment['name']} is under review — it opens "
                           f"again if the reviewer returns it")
        if not lead and assignment["assignee"] != (by or "anonymous"):
            raise Forbidden(f"this segment is assigned to "
                            f"{assignment['assignee']} ({assignment['name']})")
        return assignment

    def create_assignments(self, session_id: str, groups: List[dict], *,
                           by: Optional[str]) -> List[dict]:
        """Replace the session's assignments with `groups` — each {name,
        assignee, reviewer, segment_ids}. Refused once any assignment is
        under review or accepted (re-splitting would discard that work)."""
        if not groups:
            raise Invalid("give at least one assignment")
        now = _now()
        with self._write() as conn:
            session = self._session_row(conn, session_id)
            self._require_status(session, SESSION_OPEN, "assign")
            busy = conn.execute(
                "SELECT name FROM assignments WHERE session_id = ? AND "
                "status IN ('submitted', 'accepted')", (session_id,)).fetchall()
            if busy:
                raise Conflict("cannot re-split while an assignment is under "
                               "review or accepted: "
                               + ", ".join(r["name"] for r in busy))
            ids = {r[0] for r in conn.execute(
                "SELECT id FROM segments WHERE session_id = ?", (session_id,))}
            seen: set = set()
            for g in groups:
                if not (g.get("assignee") or "").strip():
                    raise Invalid(f"{g.get('name') or 'an assignment'} needs "
                                  f"an assignee")
                if g.get("reviewer") and g["reviewer"] == g["assignee"]:
                    raise Invalid(f"{g['assignee']} cannot review their own "
                                  f"assignment")
                for sid in g["segment_ids"]:
                    if sid not in ids:
                        raise Invalid(f"segment {sid} is not in this session")
                    if sid in seen:
                        raise Invalid(f"segment {sid} is in two assignments")
                    seen.add(sid)
            conn.execute("UPDATE segments SET assignment_id = NULL, "
                         "review_status = NULL, review_note = NULL "
                         "WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM assignments WHERE session_id = ?",
                         (session_id,))
            for n, g in enumerate(groups, start=1):
                cur = conn.execute(
                    "INSERT INTO assignments (session_id, name, assignee, "
                    "reviewer, created_by, created_at) VALUES (?,?,?,?,?,?)",
                    (session_id, (g.get("name") or f"Part {n}").strip(),
                     g["assignee"].strip(), (g.get("reviewer") or "").strip()
                     or None, by, now))
                marks = ",".join("?" * len(g["segment_ids"]))
                conn.execute(f"UPDATE segments SET assignment_id = ? WHERE "
                             f"id IN ({marks})",
                             (cur.lastrowid, *g["segment_ids"]))
            self._event(conn, session_id, "assigned", by, detail={
                "assignments": [{"name": g.get("name"),
                                 "assignee": g["assignee"],
                                 "reviewer": g.get("reviewer"),
                                 "segments": len(g["segment_ids"])}
                                for g in groups]})
        return self.assignments(session_id)

    def clear_assignments(self, session_id: str, *, by: Optional[str]) -> None:
        with self._write() as conn:
            session = self._session_row(conn, session_id)
            self._require_status(session, SESSION_OPEN, "unassign")
            busy = conn.execute(
                "SELECT COUNT(*) FROM assignments WHERE session_id = ? AND "
                "status = 'submitted'", (session_id,)).fetchone()[0]
            if busy:
                raise Conflict("an assignment is under review")
            conn.execute("UPDATE segments SET assignment_id = NULL, "
                         "review_status = NULL, review_note = NULL "
                         "WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM assignments WHERE session_id = ?",
                         (session_id,))
            self._event(conn, session_id, "unassigned", by)

    def update_assignment(self, assignment_id: int, *, by: Optional[str],
                          assignee: Optional[str] = None,
                          reviewer: Optional[str] = None,
                          name: Optional[str] = None) -> dict:
        """Reassign: None keeps a field, "" clears the reviewer."""
        with self._write() as conn:
            row = self._assignment_row(conn, assignment_id)
            new_assignee = (assignee or "").strip() or row["assignee"]
            new_reviewer = (row["reviewer"] if reviewer is None
                            else (reviewer.strip() or None))
            if new_reviewer and new_reviewer == new_assignee:
                raise Invalid(f"{new_assignee} cannot review their own "
                              f"assignment")
            conn.execute(
                "UPDATE assignments SET assignee = ?, reviewer = ?, name = ? "
                "WHERE id = ?",
                (new_assignee, new_reviewer, (name or "").strip() or row["name"],
                 assignment_id))
            self._event(conn, row["session_id"], "reassigned", by, detail={
                "assignment": row["name"], "assignee": new_assignee,
                "reviewer": new_reviewer})
        return self.assignment(assignment_id)

    def assignment(self, assignment_id: int) -> dict:
        with self._connect() as conn:
            return self._assignment_out(conn,
                                        self._assignment_row(conn, assignment_id))

    def assignments(self, session_id: str) -> List[dict]:
        with self._connect() as conn:
            self._session_row(conn, session_id)
            rows = conn.execute("SELECT * FROM assignments WHERE session_id "
                                "= ? ORDER BY id", (session_id,)).fetchall()
            return [self._assignment_out(conn, r) for r in rows]

    def submit_assignment(self, assignment_id: int, *, by: Optional[str],
                          lead: bool = True) -> dict:
        """The editor hands their part over: to the reviewer, or — with no
        reviewer — straight to accepted. Every segment must be decided."""
        with self._write() as conn:
            row = self._assignment_row(conn, assignment_id)
            if not lead and row["assignee"] != (by or "anonymous"):
                raise Forbidden(f"{row['name']} is assigned to {row['assignee']}")
            if row["status"] not in ("open", "returned"):
                raise Conflict(f"{row['name']} is {row['status']}")
            marks = ",".join("?" * len(DECIDED_STATUSES))
            undecided = conn.execute(
                f"SELECT COUNT(*) FROM segments WHERE assignment_id = ? AND "
                f"status NOT IN ({marks})",
                (assignment_id, *DECIDED_STATUSES)).fetchone()[0]
            if undecided:
                raise Conflict(f"{undecided} segment(s) in {row['name']} are "
                               f"not decided yet")
            status = "submitted" if row["reviewer"] else "accepted"
            # Returned segments go back to the reviewer as pending; the
            # reasons stay in the reviews trail.
            conn.execute("UPDATE segments SET review_status = NULL, "
                         "review_note = NULL WHERE assignment_id = ? AND "
                         "review_status = 'returned'", (assignment_id,))
            conn.execute("UPDATE assignments SET status = ?, submitted_at = ? "
                         "WHERE id = ?", (status, _now(), assignment_id))
            self._event(conn, row["session_id"], "assignment_submitted", by,
                        detail={"assignment": row["name"], "status": status})
        return self.assignment(assignment_id)

    def review_segment(self, segment_id: int, *, verdict: str,
                       note: Optional[str], by: Optional[str],
                       lead: bool = True) -> dict:
        """A reviewer's decision on one segment of a submitted assignment.
        `returned` needs a note — the editor has to know what to fix."""
        if verdict not in REVIEW_VERDICTS:
            raise Invalid(f"verdict must be one of {', '.join(REVIEW_VERDICTS)}")
        note = (note or "").strip() or None
        if verdict == "returned" and not note:
            raise Invalid("say what to fix when returning a segment")
        if note and len(note) > MAX_NOTE_CHARS:
            raise Invalid(f"a note is at most {MAX_NOTE_CHARS} characters")
        with self._write() as conn:
            row = self._segment_row(conn, segment_id)
            if row["assignment_id"] is None:
                raise Invalid("only assigned segments are reviewed")
            assignment = self._assignment_row(conn, row["assignment_id"])
            self._require_reviewer(assignment, by, lead)
            if assignment["status"] != "submitted":
                raise Conflict(f"{assignment['name']} is not under review "
                               f"({assignment['status']})")
            conn.execute("UPDATE segments SET review_status = ?, "
                         "review_note = ? WHERE id = ?",
                         (verdict, note, segment_id))
            conn.execute(
                "INSERT INTO reviews (session_id, assignment_id, segment_id, "
                "verdict, note, by, at) VALUES (?,?,?,?,?,?,?)",
                (row["session_id"], assignment["id"], segment_id, verdict,
                 note, by, _now()))
            return self._segment_out(self._segment_row(conn, segment_id))

    def finish_review(self, assignment_id: int, *, by: Optional[str],
                      lead: bool = True, accept_rest: bool = False) -> dict:
        """Close a review. `accept_rest` accepts every segment not yet
        reviewed (recorded one by one). Any returned segment sends the
        assignment back to its editor, those segments reopened as drafts;
        otherwise it is accepted."""
        now = _now()
        with self._write() as conn:
            row = self._assignment_row(conn, assignment_id)
            self._require_reviewer(row, by, lead)
            if row["status"] != "submitted":
                raise Conflict(f"{row['name']} is not under review "
                               f"({row['status']})")
            pending = [r["id"] for r in conn.execute(
                "SELECT id FROM segments WHERE assignment_id = ? AND "
                "review_status IS NULL", (assignment_id,)).fetchall()]
            if pending and not accept_rest:
                raise Conflict(f"{len(pending)} segment(s) are not reviewed "
                               f"yet — review them or accept the rest")
            for sid in pending:
                conn.execute("UPDATE segments SET review_status = 'accepted' "
                             "WHERE id = ?", (sid,))
                conn.execute(
                    "INSERT INTO reviews (session_id, assignment_id, "
                    "segment_id, verdict, note, by, at) VALUES "
                    "(?,?,?,?,?,?,?)",
                    (row["session_id"], assignment_id, sid, "accepted", None,
                     by, now))
            returned = conn.execute(
                "SELECT COUNT(*) FROM segments WHERE assignment_id = ? AND "
                "review_status = 'returned'", (assignment_id,)).fetchone()[0]
            status = "returned" if returned else "accepted"
            if returned:
                # The editor must decide these again.
                conn.execute("UPDATE segments SET status = 'draft' WHERE "
                             "assignment_id = ? AND review_status = "
                             "'returned'", (assignment_id,))
            conn.execute("UPDATE assignments SET status = ?, reviewed_by = ?, "
                         "reviewed_at = ? WHERE id = ?",
                         (status, by, now, assignment_id))
            self._event(conn, row["session_id"], "review_finished", by, detail={
                "assignment": row["name"], "status": status,
                "returned": returned})
        return self.assignment(assignment_id)

    @staticmethod
    def _require_reviewer(assignment, by: Optional[str], lead: bool) -> None:
        if not assignment["reviewer"]:
            raise Invalid(f"{assignment['name']} has no reviewer")
        if not lead and assignment["reviewer"] != (by or "anonymous"):
            raise Forbidden(f"{assignment['name']} is reviewed by "
                            f"{assignment['reviewer']}")

    def _assignment_row(self, conn, assignment_id: int) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM assignments WHERE id = ?",
                           (assignment_id,)).fetchone()
        if row is None:
            raise NotFound(f"assignment {assignment_id} not found")
        return row

    @staticmethod
    def _assignment_out(conn, row) -> dict:
        out = dict(row)
        counts = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) n FROM segments WHERE assignment_id = ? "
            "GROUP BY status", (row["id"],)).fetchall()}
        reviews = {(r["review_status"] or "pending"): r["n"] for r in conn.execute(
            "SELECT review_status, COUNT(*) n FROM segments WHERE "
            "assignment_id = ? GROUP BY review_status", (row["id"],)).fetchall()}
        out["progress"] = {s: counts.get(s, 0) for s in SEGMENT_STATUSES}
        out["segment_count"] = sum(counts.values())
        out["review"] = {"accepted": reviews.get("accepted", 0),
                         "returned": reviews.get("returned", 0),
                         "pending": reviews.get("pending", 0)}
        bounds = conn.execute(
            "SELECT MIN(seq), MAX(seq) FROM segments WHERE assignment_id = ?",
            (row["id"],)).fetchone()
        out["rows"] = ([bounds[0] + 1, bounds[1] + 1]
                       if bounds[0] is not None else None)
        return out

    # --------------------------------------------- activity (stage 7)

    def activity(self, session_id: str, *, by: Optional[str] = None,
                 offset: int = 0, limit: int = 200) -> dict:
        """Who did what, newest first: edits (the revision trail), review
        decisions and session events, with per-person totals."""
        offset, limit = max(0, offset), max(1, min(limit, 1000))
        with self._connect() as conn:
            self._session_row(conn, session_id)
            items = []
            for r in conn.execute(
                    "SELECT r.*, s.uid, s.seq FROM revisions r JOIN segments s "
                    "ON s.id = r.segment_id WHERE r.session_id = ?",
                    (session_id,)):
                items.append({
                    "kind": "edit", "at": r["at"], "by": r["by"],
                    "segment_id": r["segment_id"], "uid": r["uid"],
                    "row": r["seq"] + 1, "status": r["status"],
                    "target": r["target"], "previous": r["previous_target"],
                    "origin": r["origin"], "edit_distance": r["edit_distance"],
                    "edit_from_mt": r["edit_from_mt"],
                    "time_spent_ms": r["time_spent_ms"], "note": r["note"]})
            for r in conn.execute(
                    "SELECT v.*, s.uid, s.seq FROM reviews v LEFT JOIN segments s "
                    "ON s.id = v.segment_id WHERE v.session_id = ?",
                    (session_id,)):
                items.append({
                    "kind": "review", "at": r["at"], "by": r["by"],
                    "segment_id": r["segment_id"], "uid": r["uid"],
                    "row": r["seq"] + 1 if r["seq"] is not None else None,
                    "verdict": r["verdict"], "note": r["note"]})
            for r in conn.execute("SELECT * FROM session_events WHERE "
                                  "session_id = ?", (session_id,)):
                items.append({"kind": "event", "at": r["at"], "by": r["by"],
                              "event": r["kind"], "note": r["note"],
                              "detail": json.loads(r["detail"])
                              if r["detail"] else None})
        stats: Dict[str, dict] = {}
        for item in items:
            person = item["by"] or "anonymous"
            st = stats.setdefault(person, {
                "by": person, "edits": 0, "segments": set(), "confirmed": 0,
                "time_spent_ms": 0, "edit_from_mt": [], "reviews_accepted": 0,
                "reviews_returned": 0, "last_at": item["at"]})
            st["last_at"] = max(st["last_at"], item["at"])
            if item["kind"] == "edit":
                st["edits"] += 1
                st["segments"].add(item["segment_id"])
                st["time_spent_ms"] += item["time_spent_ms"] or 0
                if item["status"] == "confirmed":
                    st["confirmed"] += 1
                    st["edit_from_mt"].append(item["edit_from_mt"])
            elif item["kind"] == "review":
                st[f"reviews_{item['verdict']}"] += 1
        people = []
        for st in stats.values():
            dist = st.pop("edit_from_mt")
            st["segments"] = len(st["segments"])
            st["avg_edit_from_mt"] = (round(sum(dist) / len(dist), 4)
                                      if dist else None)
            people.append(st)
        people.sort(key=lambda p: (-p["edits"], p["by"]))
        if by:
            items = [i for i in items if (i["by"] or "anonymous") == by]
        items.sort(key=lambda i: (i["at"], i["kind"]), reverse=True)
        return {"total": len(items), "offset": offset, "limit": limit,
                "items": items[offset:offset + limit], "people": people}

    # ---------------------------------------------------- AI (stage 5)

    def neighbours(self, segment_id: int, n: int = 2) -> List[dict]:
        """Up to `n` segments either side in file order — context for an
        AI suggestion, with their CURRENT targets (edits included)."""
        with self._connect() as conn:
            row = self._segment_row(conn, segment_id)
            rows = conn.execute(
                "SELECT * FROM segments WHERE session_id = ? AND seq "
                "BETWEEN ? AND ? AND id != ? ORDER BY seq",
                (row["session_id"], row["seq"] - n, row["seq"] + n,
                 segment_id)).fetchall()
        return [self._segment_out(r) for r in rows]

    def ai_cached(self, key: str) -> Optional[List[dict]]:
        with self._connect() as conn:
            row = conn.execute("SELECT suggestions_json FROM ai_cache "
                               "WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def ai_record(self, *, session_id: str, segment_id: int,
                  by: Optional[str], model: str, tokens: int, cached: bool,
                  key: Optional[str] = None,
                  suggestions: Optional[List[dict]] = None) -> None:
        """Count one suggestion request; a fresh answer is also cached."""
        now = _now()
        with self._write() as conn:
            conn.execute(
                "INSERT INTO ai_usage (session_id, segment_id, by, model, "
                "tokens, cached, at) VALUES (?,?,?,?,?,?,?)",
                (session_id, segment_id, by, model, max(0, int(tokens)),
                 int(cached), now))
            if key and suggestions is not None and not cached:
                conn.execute(
                    "INSERT OR REPLACE INTO ai_cache (key, model, "
                    "suggestions_json, created_at) VALUES (?,?,?,?)",
                    (key, model, json.dumps(suggestions, ensure_ascii=False),
                     now))

    def ai_spent(self, *, session_id: str, by: Optional[str],
                 since: str) -> Dict[str, int]:
        """Tokens spent in this session, and by this user since `since`
        (an ISO timestamp — the budget window)."""
        with self._connect() as conn:
            session = conn.execute(
                "SELECT COALESCE(SUM(tokens), 0) FROM ai_usage WHERE "
                "session_id = ?", (session_id,)).fetchone()[0]
            user = conn.execute(
                "SELECT COALESCE(SUM(tokens), 0) FROM ai_usage WHERE "
                "COALESCE(by, '') = ? AND at >= ?",
                (by or "", since)).fetchone()[0]
        return {"session": int(session), "user": int(user)}

    def delete_job(self, job_id: str) -> int:
        """Remove every session of a deleted job (cascades to segments,
        revisions and events). Returns the number of sessions removed."""
        with self._write() as conn:
            return conn.execute("DELETE FROM sessions WHERE job_id = ?",
                                (job_id,)).rowcount

    def take_job(self, job_id: str) -> dict:
        """Remove a job's post-editing work and return it, table by
        table, in one transaction (nothing saved in between is lost):
        what the trash archives. `import_job` puts it back."""
        with self._write() as conn:
            ids = [r["id"] for r in conn.execute(
                "SELECT id FROM sessions WHERE job_id = ?", (job_id,))]
            out = self._take(conn, ids)
        return {"schema": SCHEMA_VERSION, "job_id": job_id, "tables": out}

    def take_session(self, session_id: str) -> dict:
        """Remove ONE session (its segments, revisions, assignments,
        reviews, events, AI usage) and return it like `take_job`: what
        deleting a session puts in the trash. `import_sessions` puts it
        back. Whatever it already wrote into its job stays there."""
        with self._write() as conn:
            row = self._session_row(conn, session_id)
            out = self._take(conn, [session_id])
        return {"schema": SCHEMA_VERSION, "job_id": row["job_id"],
                "session_id": session_id, "tables": out}

    @staticmethod
    def _take(conn, ids: List[str]) -> Dict[str, List[dict]]:
        out: Dict[str, List[dict]] = {table: [] for table in JOB_TABLES}
        if ids:
            marks = ",".join("?" * len(ids))
            for table in JOB_TABLES:
                column = "id" if table == "sessions" else "session_id"
                out[table] = [dict(r) for r in conn.execute(
                    f"SELECT * FROM {table} WHERE {column} IN ({marks}) "
                    "ORDER BY rowid", ids)]
            conn.execute(f"DELETE FROM sessions WHERE id IN ({marks})", ids)
        return out

    def import_job(self, data: dict) -> int:
        """Put back what `take_job` took. Ids are kept: every table
        here is AUTOINCREMENT, so an id once used is never handed out
        again. Columns this schema no longer has are dropped, and ones
        added since take their defaults. Refused (Conflict) when the job
        already has sessions. Returns the number of sessions restored."""
        if int(data.get("schema") or 0) > SCHEMA_VERSION:
            raise Conflict("the archive's post-editing data comes from a "
                           "newer version of the agent")
        tables = data.get("tables") or {}
        with self._write() as conn:
            if conn.execute("SELECT 1 FROM sessions WHERE job_id = ?",
                            (data.get("job_id"),)).fetchone():
                raise Conflict("the job already has post-editing sessions")
            self._put(conn, tables)
        return len(tables.get("sessions") or [])

    def import_sessions(self, data: dict) -> int:
        """Put back what `take_session` took, beside the job's other
        sessions. Refused (Conflict) when one of its ids is in use."""
        if int(data.get("schema") or 0) > SCHEMA_VERSION:
            raise Conflict("the trashed session comes from a newer version "
                           "of the agent")
        tables = data.get("tables") or {}
        ids = [row["id"] for row in tables.get("sessions") or []]
        with self._write() as conn:
            if ids and conn.execute(
                    f"SELECT 1 FROM sessions WHERE id IN "
                    f"({','.join('?' * len(ids))})", ids).fetchone():
                raise Conflict("that session is already here")
            self._put(conn, tables)
        return len(ids)

    @staticmethod
    def _put(conn, tables: Dict[str, List[dict]]) -> None:
        for table in JOB_TABLES:
            present = {r[1] for r in
                       conn.execute(f"PRAGMA table_info({table})")}
            for row in tables.get(table) or []:
                cols = [c for c in row if c in present]
                conn.execute(
                    f"INSERT INTO {table} ({','.join(cols)}) VALUES "
                    f"({','.join('?' * len(cols))})",
                    [row[c] for c in cols])

    def allow_training(self, tenant_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT allow_training FROM tenant_settings "
                               "WHERE tenant_id = ?", (tenant_id,)).fetchone()
            return bool(row and row["allow_training"])

    # ----------------------------------------------------------- helpers

    def _session_row(self, conn, session_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM sessions WHERE id = ?",
                           (session_id,)).fetchone()
        if row is None:
            raise NotFound(f"no post-editing session {session_id}")
        return row

    def _segment_row(self, conn, segment_id: int) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM segments WHERE id = ?",
                           (segment_id,)).fetchone()
        if row is None:
            raise NotFound(f"no segment {segment_id}")
        return row

    @staticmethod
    def _require_status(row, expected: str, action: str) -> None:
        if row["status"] != expected:
            raise Conflict(f"cannot {action} a session that is "
                           f"{row['status']} (must be {expected})")

    @staticmethod
    def _event(conn, session_id: str, kind: str, by: Optional[str], *,
               note: Optional[str] = None,
               detail: Optional[dict] = None) -> None:
        conn.execute(
            "INSERT INTO session_events (session_id, kind, by, at, note, "
            "detail) VALUES (?,?,?,?,?,?)",
            (session_id, kind, by, _now(), note,
             json.dumps(detail, ensure_ascii=False) if detail else None))

    def _session_out(self, conn, row) -> dict:
        counts = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) n FROM segments WHERE session_id = ? "
            "GROUP BY status", (row["id"],)).fetchall()}
        out = dict(row)
        out["progress"] = {s: counts.get(s, 0) for s in SEGMENT_STATUSES}
        raw = out.pop("write_back_json", None)
        out["write_back"] = json.loads(raw) if raw else None
        return out

    @staticmethod
    def _segment_out(row) -> dict:
        out = dict(row)
        out["keys"] = json.loads(out.pop("keys_json") or "[]")
        out["findings"] = json.loads(out.pop("findings_json") or "[]")
        out["added"] = bool(out.get("added"))
        out["qa"] = json.loads(out.pop("qa_json", None) or "[]")
        if not out["lock_until"] or out["lock_until"] <= time.time():
            out["lock_by"], out["lock_until"] = None, None
        return out

    @staticmethod
    def _revision_out(row) -> dict:
        out = dict(row)
        out["origin_detail"] = (json.loads(out["origin_detail"])
                                if out["origin_detail"] else None)
        out["qa"] = json.loads(out.pop("qa_json", None) or "[]")
        return out

    @staticmethod
    def _event_out(row) -> dict:
        out = dict(row)
        out["detail"] = json.loads(out["detail"]) if out["detail"] else None
        return out
