"""The glossary's activity log: time, person, what happened.

Versions say what the glossary was; this says how it got there — who
approved a version, wrote a glossary session back, started a restore,
kept or accepted a locked term at a later G1, raised, dismissed or
resolved a flag, and when an undo or rewind took versions away.

    jobs/<id>/glossary_log.jsonl      one JSON object per line, appended

It lives beside the stage folders, not in them, so an undo or a rewind
(which restores s3) cannot roll the log back with the glossary: the log
is how you find out it happened. Lines are never edited or removed.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

FILENAME = "glossary_log.jsonl"
_LOCK = threading.Lock()

#: action → how the history page words it
ACTIONS = {
    "version_frozen": "approved the glossary (G1)",
    "version_written": "approved a glossary session",
    "staged_edited": "approved a glossary session (before G1)",
    "restore_started": "started a restore",
    "locked_change_kept": "kept a locked term",
    "locked_change_accepted": "accepted a locked term change",
    "flag_raised": "flagged a term",
    "flag_dismissed": "dismissed a flag",
    "flag_reopened": "reopened a flag",
    "flags_resolved": "resolved flags",
    "versions_removed": "undid glossary versions",
}


def _path(job) -> Path:
    return Path(job.store.job_dir) / FILENAME


def append(job, action: str, *, by: Optional[str],
           locale: Optional[str] = None, **detail: Any) -> Dict[str, Any]:
    """Add one line. Never raises for a log problem's sake: the action it
    records has already happened."""
    entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "by": by, "action": action, "locale": locale,
             **{k: v for k, v in detail.items() if v is not None}}
    try:
        with _LOCK, _path(job).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except (OSError, TypeError, AttributeError):
        pass                                  # no job folder to log into
    return entry


def read(job, *, locale: Optional[str] = None) -> List[Dict[str, Any]]:
    """Logged events, newest first; with `locale`, that language's and the
    job-wide ones (locale None)."""
    path = _path(job)
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue                          # a torn last line
        if locale is None or entry.get("locale") in (None, locale):
            out.append(entry)
    return list(reversed(out))


def version_map(job) -> Dict[str, int]:
    """Newest frozen version per locale, to see what an undo took away."""
    from .glossary_versions import latest_version
    try:
        locales = job._intake().target_locales
    except Exception:                         # noqa: BLE001 — log only
        return {}
    return {loc: latest_version(job.store.stage_dir(3), loc)
            for loc in locales}


def note_removed(job, before: Dict[str, int], *, by: Optional[str],
                 how: str, reason: Optional[str] = None) -> None:
    """Log the glossary versions an undo or rewind took away, if any."""
    after = version_map(job)
    for loc, was in before.items():
        now = after.get(loc, 0)
        if now < was:
            append(job, "versions_removed", by=by, locale=loc, how=how,
                   reason=reason,
                   removed=[f"v{v}" for v in range(now + 1, was + 1)],
                   now=f"v{now}" if now else "none (before G1)")
