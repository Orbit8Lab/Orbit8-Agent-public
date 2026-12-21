"""Glossary flags: a sentence post-editor marks a term to fix later.

Editing sentences is where a wrong glossary term shows: the locked
rendering does not fit the scene, or a name that should be a term is
missing. The editor should not stop and change the glossary there (a
locked term changes every string that uses it), so they flag it: the
term, what it should be, why, and the string where it showed. A glossary
post-editing session started later picks the open flags up: a flagged
term carries the flags as a finding, a flagged term the glossary does not
have yet is added to the session, and "flagged only" makes a session of
just those terms. Writing that session back closes its flags.

    jobs/<id>/glossary_flags.json
      {"version": 1, "flags": [{id, locale, term, in_glossary, current,
        suggestion, note, uid, keys, source, target, status, session_id,
        resolution, by, at, updated_by, updated_at}]}

Status: open → resolved (a glossary session that held the term was
written back; `resolution` says changed | kept | removed | added) or
dismissed (a person decided it needs nothing). Nothing is deleted. While a
glossary session that picked a flag up is open, the flag stays open and
names the session, so a second session does not pick it up again.
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

FILENAME = "glossary_flags.json"
STATUSES = ("open", "resolved", "dismissed")
MAX_TERM_CHARS = 200
MAX_TEXT_CHARS = 2000

_LOCK = threading.Lock()


class FlagError(ValueError):
    """A flag that cannot be raised or changed; the message says why."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _path(job) -> Path:
    return Path(job.store.job_dir) / FILENAME


def _read(job) -> Dict[str, Any]:
    path = _path(job)
    if not path.exists():
        return {"version": 1, "flags": []}
    return json.loads(path.read_text("utf-8"))


def _write(job, data: Dict[str, Any]) -> None:
    path = _path(job)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(path)


def _text(value: Optional[str], what: str, limit: int = MAX_TEXT_CHARS) -> str:
    value = (value or "").strip()
    if len(value) > limit:
        raise FlagError(f"{what} is at most {limit} characters")
    return value


def load(job, *, locale: Optional[str] = None,
         status: Optional[str] = None) -> List[Dict[str, Any]]:
    """Flags, oldest first, optionally of one language and status."""
    return [f for f in _read(job)["flags"]
            if (locale is None or f["locale"] == locale)
            and (status is None or f["status"] == status)]


def for_uid(job, locale: str, uid: str) -> List[Dict[str, Any]]:
    """The flags raised on one string, open ones first."""
    flags = [f for f in load(job, locale=locale) if f["uid"] == uid]
    return sorted(flags, key=lambda f: f["status"] != "open")


def raise_flag(job, *, locale: str, term: str, by: Optional[str],
               string: Dict[str, Any], glossary: Dict[str, dict],
               suggestion: str = "", note: str = "") -> Dict[str, Any]:
    """Flag `term` as seen in `string` (uid, keys, source, target).

    `glossary`: the language's current terms (term → entry). A term it
    has is matched case-insensitively and stored under its glossary
    spelling; one it lacks is a missing term and needs a suggestion, since
    a glossary session can only add a term with a translation. Flagging
    the same term on the same string again updates the open flag."""
    term = _text(term, "a term", MAX_TERM_CHARS)
    if not term:
        raise FlagError("name the term to flag")
    suggestion = _text(suggestion, "a suggestion", MAX_TERM_CHARS)
    note = _text(note, "a note")
    source = string.get("source") or ""
    if term.lower() not in source.lower():
        raise FlagError(f"{term!r} is not in this string's source")
    by_key = {name.lower(): name for name in glossary}
    name = by_key.get(term.lower())
    if name is None and not suggestion:
        raise FlagError(f"{term!r} is not in the glossary: suggest its "
                        f"translation so it can be added")
    if name is not None and not (suggestion or note):
        raise FlagError("say what is wrong: a suggestion or a note")
    entry = glossary.get(name) if name else None
    with _LOCK:
        data = _read(job)
        for flag in data["flags"]:
            if (flag["status"] == "open" and flag["locale"] == locale
                    and flag["uid"] == string["uid"]
                    and flag["term"].lower() == (name or term).lower()):
                flag.update(suggestion=suggestion, note=note,
                            target=string.get("target") or "",
                            updated_by=by, updated_at=_now())
                _write(job, data)
                _log(job, "flag_raised", flag, by, updated=True)
                return flag
        flag = {
            "id": uuid.uuid4().hex[:12], "locale": locale,
            "term": name or term, "in_glossary": name is not None,
            "current": (entry or {}).get("translation") or "",
            "suggestion": suggestion, "note": note,
            "uid": string["uid"], "keys": list(string.get("keys") or []),
            "source": source, "target": string.get("target") or "",
            "status": "open", "session_id": None, "resolution": None,
            "by": by, "at": _now(), "updated_by": None, "updated_at": None,
        }
        data["flags"].append(flag)
        _write(job, data)
        _log(job, "flag_raised", flag, by)
        return flag


def update(job, flag_id: str, *, status: str,
           by: Optional[str]) -> Dict[str, Any]:
    """Dismiss a flag, or open a dismissed one again."""
    if status not in ("open", "dismissed"):
        raise FlagError("a flag can be set to open or dismissed")
    with _LOCK:
        data = _read(job)
        flag = next((f for f in data["flags"] if f["id"] == flag_id), None)
        if flag is None:
            raise KeyError(flag_id)
        if flag["status"] == "resolved":
            raise FlagError("this flag was resolved by a glossary session")
        flag.update(status=status, updated_by=by, updated_at=_now())
        if status == "open":
            flag["session_id"] = None
        _write(job, data)
        _log(job, "flag_dismissed" if status == "dismissed"
             else "flag_reopened", flag, by)
        return flag


def pending(job, locale: str,
            session_active: Callable[[str], bool]) -> List[Dict[str, Any]]:
    """Open flags of `locale` that no open glossary session holds yet."""
    return [f for f in load(job, locale=locale, status="open")
            if not (f.get("session_id") and session_active(f["session_id"]))]


def by_term(flags: Iterable[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Flags grouped by term (lower-case key), in the order raised."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for flag in flags:
        out.setdefault(flag["term"].lower(), []).append(flag)
    return out


def finding(flags: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The finding a glossary session shows on a flagged term."""
    first = flags[0]
    where = ", ".join(dict.fromkeys(
        (f["keys"][0] if f["keys"] else f["uid"]) for f in flags))
    notes = "; ".join(dict.fromkeys(
        f"{f['by'] or 'someone'}: {f['note']}" for f in flags if f["note"]))
    suggestions = list(dict.fromkeys(f["suggestion"] for f in flags
                                     if f["suggestion"]))
    message = (f"flagged in sentence post-editing ({len(flags)}× · {where})"
               + (f" — {notes}" if notes else ""))
    return {"bug_type": "glossary_flagged", "severity": "medium",
            "message": message, "evidence": first["source"],
            "suggested_fix": suggestions[0] if suggestions else None,
            "source": "flag"}


def picked_up(job, flag_ids: Iterable[str], session_id: str) -> None:
    """Record that a glossary session now holds these flags."""
    ids = set(flag_ids)
    if not ids:
        return
    with _LOCK:
        data = _read(job)
        for flag in data["flags"]:
            if flag["id"] in ids:
                flag["session_id"] = session_id
        _write(job, data)


def resolve(job, session_id: str, edits: List[Dict[str, Any]],
            skipped: Iterable[str], *, by: Optional[str]) -> int:
    """Close the flags a written-back glossary session held. A term the
    write-back skipped (changed in the glossary meanwhile) stays open, free
    for the next session. Returns how many flags were resolved."""
    decided = {e["term"].lower(): e for e in edits}
    skipped = {s.lower() for s in skipped}
    count = 0
    done: List[Dict[str, Any]] = []
    with _LOCK:
        data = _read(job)
        for flag in data["flags"]:
            if flag["status"] != "open" or flag.get("session_id") != session_id:
                continue
            key = flag["term"].lower()
            edit = decided.get(key)
            if edit is None or key in skipped:
                flag["session_id"] = None
                continue
            flag.update(status="resolved", resolution=_resolution(edit),
                        updated_by=by, updated_at=_now())
            count += 1
            done.append(flag)
        _write(job, data)
    if done:
        from . import glossary_log
        glossary_log.append(
            job, "flags_resolved", by=by, locale=done[0].get("locale"),
            session_id=session_id, count=count,
            terms=sorted({f"{f['term']} ({f['resolution']})" for f in done}))
    return count


def _log(job, action: str, flag: Dict[str, Any], by: Optional[str],
         updated: bool = False) -> None:
    from . import glossary_log
    glossary_log.append(job, action, by=by, locale=flag["locale"],
                        term=flag["term"], flag_id=flag["id"],
                        suggestion=flag["suggestion"] or None,
                        note=flag["note"] or None,
                        string=(flag["keys"] or [flag["uid"]])[0],
                        updated=True if updated else None)


def _resolution(edit: Dict[str, Any]) -> str:
    if edit["status"] == "removed" or edit.get("resolution") == "not_a_term":
        return "removed"
    if edit.get("added") and edit["status"] == "confirmed":
        return "added"
    if (edit["status"] == "confirmed"
            and (edit.get("target") or "") != (edit.get("snapshot") or "")):
        return "changed"
    return "kept"


def apply_to_session(segments: List[Dict[str, Any]],
                     flags: List[Dict[str, Any]], *, only_flagged: bool
                     ) -> tuple:
    """Mark a new glossary session's terms with the open flags.

    Returns (segments, missing, used): the segments (only the flagged ones
    with `only_flagged`), each flagged one carrying the flags' finding;
    `missing` — term → flags for terms the glossary lacks, to add to the
    session; `used` — the ids of every flag the session now holds."""
    grouped = by_term(flags)
    out, used, seen = [], [], set()
    for seg in segments:
        key = seg["uid"][len("term:"):].lower()
        group = grouped.get(key)
        if group:
            seg = {**seg, "findings": [*(seg.get("findings") or []),
                                       finding(group)],
                   "mtpe_reason": "flagged"}
            used.extend(f["id"] for f in group)
            seen.add(key)
        if group or not only_flagged:
            out.append(seg)
    missing = {}
    for key, group in grouped.items():
        if key not in seen:
            missing[group[0]["term"]] = group
            used.extend(f["id"] for f in group)
    return out, missing, used
