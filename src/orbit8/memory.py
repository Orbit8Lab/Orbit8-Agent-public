"""Memory: three lifetimes, three stores (design §6).

| Store        | Scope            | Write rule                              |
|--------------|------------------|-----------------------------------------|
| Graph state  | one stage-run    | discarded on completion (langgraph)     |
| Job asset    | one job          | append-only; T1 glossary frozen at G1   |
| Tenant/genre | across jobs      | curated, NEVER auto-written             |

Everything is namespaced by (tenant_id, job_id): multi-tenant leakage in a
glossary is a client-losing bug.
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .safe_names import is_locale, safe_filename_part
from .schemas import Domain, Finding, SegmentRef, UniqueString

# EchoProvider stubs must never poison the TM (dry-run guard, ported from
# locpipe/providers.py::is_dry_run_stub).
_STUB_RE = re.compile(r"^\[[a-z]{2,3}(-[A-Za-z]{2,4})?\]")


def is_dry_run_stub(text: str) -> bool:
    return bool(_STUB_RE.match(text))


# ------------------------------------------------------------------ run DB

def target_hash(target: Optional[str]) -> Optional[str]:
    """Short hash of a target text; None for no target."""
    if not (target or "").strip():
        return None
    import hashlib
    return hashlib.sha256(target.encode("utf-8")).hexdigest()[:16]


class RunDB:
    """Per-(job, locale) segment store. Graph state holds SegmentRef IDs
    only — the text and per-string status live here (design §4)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.conn = sqlite3.connect(self.path)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS segments (
                uid TEXT PRIMARY KEY,
                text TEXT NOT NULL,
                keys_json TEXT NOT NULL,
                context TEXT,
                domain TEXT NOT NULL DEFAULT 'ui',
                confidence REAL NOT NULL DEFAULT 1.0,
                status TEXT NOT NULL DEFAULT 'pending',
                target TEXT,
                resolution TEXT,
                findings_json TEXT NOT NULL DEFAULT '[]',
                group_id TEXT,
                seq INTEGER
            )""")
        # Additive migration: a job seeded before grouping existed keeps
        # working, it just batches the old way (group_id NULL → the blind
        # slice). Dropping the DB to gain grouping would throw away every
        # translation already accepted in it.
        existing = {row[1] for row in
                    self.conn.execute("PRAGMA table_info(segments)")}
        # #91: which LQA run reviewed each string, how (`reviewed` by the
        # AI tier, or `mechanical_only` when its AI batch failed or the run
        # was deterministic), and a hash of the target it saw, so a later
        # edit shows up as "changed since review".
        # #125: a string whose text changed in a new version of the
        # sources starts from the translation (and resolution) its old
        # text had (and that text, so the translator can see what changed).
        for column, decl in (("group_id", "TEXT"), ("seq", "INTEGER"),
                             ("lqa_attempt", "INTEGER"),
                             ("lqa_state", "TEXT"), ("lqa_hash", "TEXT"),
                             ("previous_target", "TEXT"),
                             ("previous_resolution", "TEXT"),
                             ("previous_text", "TEXT")):
            if column not in existing:
                self.conn.execute(
                    f"ALTER TABLE segments ADD COLUMN {column} {decl}")
        # #125: strings a new version of the sources removed. They leave
        # `segments`, so nothing that reads translations (delivery, LQA,
        # counts, post-editing) ever sees them, and come back whole if a
        # later version has them again.
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS retired_segments (
                uid TEXT PRIMARY KEY,
                row_json TEXT NOT NULL,
                retired_in INTEGER,
                retired_at TEXT NOT NULL
            )""")
        self.conn.commit()

    # ---------------------------------------------- new source versions

    def _columns(self) -> List[str]:
        return [row[1] for row in
                self.conn.execute("PRAGMA table_info(segments)")]

    def retire(self, uids, *, drop: Optional[int] = None,
               at: Optional[str] = None) -> int:
        """Move these strings out of `segments`, whole (#125)."""
        uids = list(uids)
        if not uids:
            return 0
        from datetime import datetime, timezone
        at = at or datetime.now(timezone.utc).isoformat(timespec="seconds")
        cols = self._columns()
        moved = 0
        for uid in uids:
            row = self.conn.execute(
                f"SELECT {', '.join(cols)} FROM segments WHERE uid = ?",
                (uid,)).fetchone()
            if row is None:
                continue
            self.conn.execute(
                "INSERT OR REPLACE INTO retired_segments "
                "(uid, row_json, retired_in, retired_at) VALUES (?, ?, ?, ?)",
                (uid, json.dumps(dict(zip(cols, row)), ensure_ascii=False),
                 drop, at))
            self.conn.execute("DELETE FROM segments WHERE uid = ?", (uid,))
            moved += 1
        self.conn.commit()
        return moved

    def restore(self, uid: str) -> bool:
        """Bring a retired string back as it was (#125)."""
        found = self.conn.execute(
            "SELECT row_json FROM retired_segments WHERE uid = ?",
            (uid,)).fetchone()
        if found is None:
            return False
        data = json.loads(found[0])
        cols = [c for c in self._columns() if c in data]
        self.conn.execute(
            f"INSERT OR REPLACE INTO segments ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))})",
            [data[c] for c in cols])
        self.conn.execute("DELETE FROM retired_segments WHERE uid = ?",
                          (uid,))
        self.conn.commit()
        return True

    def retired(self) -> List[dict]:
        """Every retired string: its row as it was, and when it left."""
        out = []
        for uid, row_json, drop, at in self.conn.execute(
                "SELECT uid, row_json, retired_in, retired_at "
                "FROM retired_segments ORDER BY uid"):
            out.append({**json.loads(row_json), "retired_in": drop,
                        "retired_at": at})
        return out

    def place(self, u: UniqueString) -> None:
        """A string kept by a new version: where it is now (keys, context,
        conversation), with its translation and status untouched."""
        self.conn.execute(
            "UPDATE segments SET keys_json = ?, context = ?, group_id = ?, "
            "seq = ? WHERE uid = ?",
            (json.dumps(u.keys, ensure_ascii=False), u.context, u.group_id,
             u.seq, u.uid))
        self.conn.commit()

    def set_previous(self, uid: str, target: Optional[str],
                     resolution: Optional[str],
                     text: Optional[str] = None) -> None:
        self.conn.execute(
            "UPDATE segments SET previous_target = ?, previous_resolution = ?, "
            "previous_text = ? WHERE uid = ?", (target, resolution, text, uid))
        self.conn.commit()

    def previous(self, uid: str) -> Optional[dict]:
        """A changed string's old translation: {target, resolution, text}
        (`text` is None for versions applied before it was kept)."""
        row = self.conn.execute(
            "SELECT previous_target, previous_resolution, previous_text "
            "FROM segments WHERE uid = ?", (uid,)).fetchone()
        if row is None or row[0] is None:
            return None
        return {"target": row[0], "resolution": row[1], "text": row[2]}

    def seed(self, uniques: List[UniqueString]) -> None:
        self.conn.executemany(
            "INSERT OR IGNORE INTO segments "
            "(uid, text, keys_json, context, group_id, seq) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(u.uid, u.text, json.dumps(u.keys, ensure_ascii=False),
              u.context, u.group_id, u.seq)
             for u in uniques])
        self.conn.commit()

    def label(self, uid: str, domain: Domain, confidence: float = 1.0) -> None:
        self.conn.execute(
            "UPDATE segments SET domain = ?, confidence = ? WHERE uid = ?",
            (domain.value, confidence, uid))
        self.conn.commit()

    def record(self, uid: str, *, status: str, target: Optional[str] = None,
               resolution: Optional[str] = None,
               findings: Optional[List[Finding]] = None) -> None:
        self.conn.execute(
            "UPDATE segments SET status = ?, target = COALESCE(?, target), "
            "resolution = COALESCE(?, resolution), findings_json = ? WHERE uid = ?",
            (status, target, resolution,
             json.dumps([f.model_dump(mode="json") for f in (findings or [])],
                        ensure_ascii=False), uid))
        self.conn.commit()

    def mark_lqa(self, uids, *, attempt: int, state: str) -> None:
        """Record that LQA `attempt` covered these strings (#91)."""
        rows = self.conn.execute(
            f"SELECT uid, target FROM segments WHERE uid IN "
            f"({','.join('?' * len(uids))})", list(uids)).fetchall() if uids else []
        self.conn.executemany(
            "UPDATE segments SET lqa_attempt = ?, lqa_state = ?, lqa_hash = ? "
            "WHERE uid = ?",
            [(attempt, state, target_hash(target), uid) for uid, target in rows])
        self.conn.commit()

    def lqa_coverage(self) -> Dict[str, dict]:
        """uid -> {attempt, state, hash, current_hash} for every string."""
        rows = self.conn.execute(
            "SELECT uid, target, lqa_attempt, lqa_state, lqa_hash "
            "FROM segments").fetchall()
        return {uid: {"attempt": attempt, "state": state, "hash": h,
                      "current_hash": target_hash(target)}
                for uid, target, attempt, state, h in rows}

    def get(self, uid: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT uid, text, keys_json, context, domain, confidence, status, "
            "target, resolution, findings_json, group_id, seq "
            "FROM segments WHERE uid = ?",
            (uid,)).fetchone()
        return self._row(row) if row else None

    def by_status(self, *statuses: str) -> List[dict]:
        marks = ",".join("?" * len(statuses))
        rows = self.conn.execute(
            f"SELECT uid, text, keys_json, context, domain, confidence, status, "
            f"target, resolution, findings_json, group_id, seq "
            f"FROM segments WHERE status IN ({marks}) ORDER BY uid",
            statuses).fetchall()
        return [self._row(r) for r in rows]

    def all_segments(self) -> List[dict]:
        rows = self.conn.execute(
            "SELECT uid, text, keys_json, context, domain, confidence, status, "
            "target, resolution, findings_json, group_id, seq "
            "FROM segments ORDER BY uid").fetchall()
        return [self._row(r) for r in rows]

    def refs(self, *statuses: str) -> List[SegmentRef]:
        return [SegmentRef(uid=s["uid"], domain=Domain(s["domain"]),
                           group_id=s.get("group_id"), seq=s.get("seq"))
                for s in (self.by_status(*statuses) if statuses
                          else self.all_segments())]

    def counts(self) -> Dict[str, int]:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) FROM segments GROUP BY status").fetchall()
        return {status: n for status, n in rows}

    @staticmethod
    def _row(row) -> dict:
        return {
            "uid": row[0], "text": row[1], "keys": json.loads(row[2]),
            "context": row[3], "domain": row[4], "confidence": row[5],
            "status": row[6], "target": row[7], "resolution": row[8],
            "findings": [Finding.model_validate(f) for f in json.loads(row[9])],
            "group_id": row[10] if len(row) > 10 else None,
            "seq": row[11] if len(row) > 11 else None,
        }


# ---------------------------------------------------------------------- TM

class TranslationMemory:
    """Job-scoped, append-only. Human-confirmed MTPE edits write back with
    origin='human' and win lookups over machine pairs; a client's own TM
    (origin='client', #59) ranks between them."""

    # human > client (a client's own TM, #59) > machine
    _RANK = ("CASE origin WHEN 'human' THEN 0 WHEN 'client' THEN 1 "
             "ELSE 2 END")

    #: What may stand as the truth a translation is checked against (#166):
    #: a person's confirmed edit, or a client file used at `locked` trust —
    #: and never a pair that breaks the glossary. A `reference` file is
    #: "never used directly", so it is not truth either.
    _TRUTH = ("(origin = 'human' OR (origin = 'client' AND trust = "
              "'locked')) AND clash = 0")
    #: What a translator may be shown as an example to follow (#167).
    _EXAMPLE = "clash = 0 AND COALESCE(trust, '') != 'reference'"

    def __init__(self, path: Path):
        self._similar_index: Dict[str, tuple] = {}
        self.conn = sqlite3.connect(Path(path))
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS tm (
                source TEXT NOT NULL,
                target TEXT NOT NULL,
                locale TEXT NOT NULL,
                origin TEXT NOT NULL DEFAULT 'machine',
                -- client pairs: the file's trust level (tm_files.TRUST)
                trust TEXT,
                -- 1: the pair breaks a locked glossary term
                clash INTEGER NOT NULL DEFAULT 0,
                UNIQUE(source, locale, origin)
            )""")
        columns = {r[1] for r in self.conn.execute("PRAGMA table_info(tm)")}
        if "trust" not in columns:
            self.conn.execute("ALTER TABLE tm ADD COLUMN trust TEXT")
        if "clash" not in columns:
            self.conn.execute("ALTER TABLE tm ADD COLUMN clash INTEGER NOT "
                              "NULL DEFAULT 0")
        self.conn.commit()

    def store(self, source: str, target: str, locale: str,
              origin: str = "machine", *, trust: Optional[str] = None,
              clash: bool = False) -> None:
        if is_dry_run_stub(target):
            return                               # poisoned-reuse guard
        self.conn.execute(
            "INSERT OR REPLACE INTO tm (source, target, locale, origin, "
            "trust, clash) VALUES (?, ?, ?, ?, ?, ?)",
            (source, target, locale, origin, trust, int(bool(clash))))
        self.conn.commit()

    def clear_origin(self, origin: str) -> None:
        """Remove every pair of one origin — how a client TM reference is
        replaced or removed (references.load_tm)."""
        self.conn.execute("DELETE FROM tm WHERE origin = ?", (origin,))
        self.conn.commit()

    def lookup(self, source: str, locale: str,
               origins: Optional[Tuple[str, ...]] = None) -> Optional[str]:
        """The best stored translation of `source`; `origins` limits which
        kinds of pair may answer."""
        only = (f" AND origin IN ({','.join('?' * len(origins))})"
                if origins else "")
        row = self.conn.execute(
            f"SELECT target FROM tm WHERE source = ? AND locale = ?{only} "
            f"ORDER BY {self._RANK} LIMIT 1",
            (source, locale, *(origins or ()))).fetchone()
        return row[0] if row else None

    def examples(self, locale: str, limit: int = 3) -> List[Tuple[str, str]]:
        rows = self.conn.execute(
            f"SELECT source, target FROM tm WHERE locale = ? AND "
            f"{self._EXAMPLE} ORDER BY {self._RANK} LIMIT ?",
            (locale, limit)).fetchall()
        return [(s, t) for s, t in rows]

    def example_pairs(self, locale: str) -> List[Tuple[str, str, str]]:
        """Every pair a translator may follow: (source, target, origin),
        best-ranked first (#167 picks the similar ones per batch)."""
        rows = self.conn.execute(
            f"SELECT source, target, origin FROM tm WHERE locale = ? AND "
            f"{self._EXAMPLE} ORDER BY {self._RANK}", (locale,)).fetchall()
        return [(s, t, o) for s, t, o in rows]

    #: A similar earlier translation shown to the translator scores at
    #: least this (pe/tm.py word score). Lower than the editor's 70: a
    #: prompt example that shares the sentence's shape helps even when a
    #: few words differ.
    SIMILAR_MIN = 60

    def similar(self, locale: str, texts: List[str], *, limit: int = 5,
                min_score: int = SIMILAR_MIN) -> List[Tuple[str, str]]:
        """The earlier translations most like `texts` (#167): what the
        translator is shown for one batch, best match first, one pair per
        source. Only pairs a translator may follow (`_EXAMPLE`: no
        reference file, nothing the glossary refused). An empty list when
        nothing is similar — an unrelated pair is no example at all."""
        from .pe.tm import Index
        # (rows, newest rowid): INSERT OR REPLACE gives a new rowid, so an
        # edited pair invalidates the index too
        count = tuple(self.conn.execute(
            f"SELECT COUNT(*), MAX(rowid) FROM tm WHERE locale = ? AND "
            f"{self._EXAMPLE}", (locale,)).fetchone())
        cached = self._similar_index.get(locale)
        if cached is None or cached[0] != count:
            cached = (count, Index(
                {"source": s, "target": t, "origin": o, "rank": i}
                for i, (s, t, o) in enumerate(self.example_pairs(locale))))
            self._similar_index[locale] = cached
        index = cached[1]
        if not len(index):
            return []
        best: Dict[str, Tuple[int, int, str]] = {}
        for text in texts:
            for value, entry in index.search(text, min_score=min_score):
                if value == 100:
                    continue          # the string itself: reuse, not example
                key = (-value, entry["rank"])
                seen = best.get(entry["source"])
                if seen is None or key < seen[:2]:
                    best[entry["source"]] = (*key, entry["target"])
        ranked = sorted(best.items(), key=lambda kv: kv[1][:2])
        return [(source, target) for source, (_, _, target) in ranked[:limit]]

    def rendering_map(self, locale: str, *,
                      truth_only: bool = False) -> Dict[str, str]:
        """source → target. `truth_only`: only pairs that may stand as the
        truth a translation is checked against (`_TRUTH`)."""
        only = f" AND {self._TRUTH}" if truth_only else ""
        rows = self.conn.execute(
            f"SELECT source, target FROM tm WHERE locale = ?{only} "
            f"ORDER BY {self._RANK} DESC", (locale,)).fetchall()
        return dict(rows)          # human pairs overwrite machine pairs


# ------------------------------------------------------------ tenant memory

class TenantMemory:
    """Cross-job store: T2 genre wording families and adjudicated precedents.

    Curated, never auto-written (design §6): agents and stage graphs may only
    `propose_*` — proposals land in an inbox for explicit human curation.
    Feeding back every reviewer rejection uncritically teaches the system to
    stop flagging whatever a rushed reviewer dismissed in bulk, so precedent
    promotion requires MIN_PRECEDENT_COUNT consistent observations.
    """

    MIN_PRECEDENT_COUNT = 3

    def __init__(self, root: Path, tenant_id: str):
        self.dir = Path(root) / "tenants" / tenant_id
        self.inbox = self.dir / "inbox"

    # -- reads (curated data only) -------------------------------------

    def genre_glossary(self, genre: str, locale: str) -> Dict[str, str]:
        """T2 layer for the merged GlossaryBrief (T1 wins conflicts).
        `genre` is free text from the intake form; one that is not a plain
        folder name ("rpg/../..") simply has no genre glossary."""
        if safe_filename_part(genre) != genre or not is_locale(locale):
            return {}
        path = self.dir / "genre" / genre / f"{locale}.json"
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))

    def suppressions(self) -> List[dict]:
        """Curated false-positive suppression rules for LQA T3."""
        path = self.dir / "suppressions.json"
        if not path.exists():
            return []
        return json.loads(path.read_text(encoding="utf-8"))

    # -- proposals (the only write path for automation) ----------------

    def propose(self, kind: str, payload: dict) -> Path:
        """Append a curation proposal; a human promotes it (or not)."""
        self.inbox.mkdir(parents=True, exist_ok=True)
        path = self.inbox / f"{kind}.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return path
