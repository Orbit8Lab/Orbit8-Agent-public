"""Live progress for the job page: how far each locale has got.

The pipeline records every string's status in `runs/<locale>.db` as it
works (translate.py and lqa.py commit per segment), so counting statuses
there shows movement INSIDE a long step — "zh 640/1400 accepted" — not
only between steps.

Read-only on purpose: the worker thread is writing these databases, and
`RunDB()` would run its schema migration on open. A read-only URI never
writes, never creates a missing file, and a locked or half-created
database is skipped rather than failing the page.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Dict, List

from ..controller import Job

#: Statuses that mean a string needs no more machine work.
DONE_STATUSES = ("accepted",)


def locale_progress(job: Job, locales: List[str]) -> List[Dict]:
    out = []
    for locale in locales:
        counts = _counts(job.store.job_dir / "runs" / f"{locale}.db")
        if counts is None:
            continue
        total = sum(counts.values())
        done = sum(counts.get(s, 0) for s in DONE_STATUSES)
        out.append({"locale": locale, "total": total, "done": done,
                    "by_status": counts})
    return out


def _counts(path: Path):
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)
        try:
            rows = conn.execute(
                "SELECT status, COUNT(*) FROM segments GROUP BY status"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return {str(status): int(n) for status, n in rows}
