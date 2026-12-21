"""Glossary history: the frozen versions of a job's glossary, what changed
between any two, one term across them, restoring terms from an earlier
version, and the check at a later glossary approval.

Versions are never edited or deleted (glossary_versions.py): every
translation can name the glossary it was made with. So going back is a new
version too. "Restore terms" opens a glossary post-editing session with
the chosen terms set to their old values; a person approves it, and the
usual write-back makes v<N+1> and sends the strings that use them back for
review.

At a later version of the sources (#125) the glossary is staged again and
G1 freezes the next version from it. A locked term whose rendering would
change there — memory, a client file or an edit put another one in — is a
G1 blocker until a lead keeps the locked rendering or accepts the change
(live: 瘟疫点 locked as "Plague Node" came back as "Plague Point" in v2 and
nobody saw it). Decisions are kept per round:

    s3/locked_changes.json
      {"round": <n or 0>, "decisions": {locale: {term_lower:
          {term, decision: keep|accept, value, by, at}}}}
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .glossary_versions import frozen_path, latest_version

DECISIONS_FILE = "locked_changes.json"


class HistoryError(ValueError):
    """A request the history cannot answer; the message says why."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _s3(job) -> Path:
    return job.store.stage_dir(3)


def _text(entry: Optional[dict]) -> str:
    return ((entry or {}).get("translation") or "").strip()


def _lower(terms: Dict[str, dict]) -> Dict[str, Tuple[str, dict]]:
    return {name.lower(): (name, entry) for name, entry in terms.items()}


# ------------------------------------------------------------ versions

def numbers(job, locale: str) -> List[int]:
    """The frozen versions of `locale`, oldest first."""
    top = latest_version(_s3(job), locale)
    return [v for v in range(1, top + 1)
            if frozen_path(_s3(job), locale, v).exists()]


def load(job, locale: str, version: int) -> Tuple[dict, Dict[str, dict]]:
    """(the version's record without its terms, its terms)."""
    path = frozen_path(_s3(job), locale, version)
    if not path.exists():
        raise HistoryError(f"there is no glossary v{version} for {locale}")
    data = json.loads(path.read_text(encoding="utf-8"))
    terms = (data.get("payload") or {}).get("terms") or {}
    meta = {k: v for k, v in data.items() if k != "payload"}
    return meta, terms


def diff_terms(old: Dict[str, dict], new: Dict[str, dict]) -> Dict[str, list]:
    """What changed from `old` to `new` (terms matched in any case):
    added, removed, and changed rendering, lock or type."""
    before, after = _lower(old), _lower(new)
    out: Dict[str, list] = {"added": [], "removed": [], "changed": []}
    for key, (name, entry) in after.items():
        if key not in before:
            out["added"].append({"term": name, "to": _view(entry)})
            continue
        was = before[key][1]
        if _key(_view(was)) != _key(_view(entry)):
            out["changed"].append({"term": name, "from": _view(was),
                                   "to": _view(entry)})
    for key, (name, entry) in before.items():
        if key not in after:
            out["removed"].append({"term": name, "from": _view(entry)})
    for rows in out.values():
        rows.sort(key=lambda r: r["term"])
    return out


def _view(entry: dict) -> dict:
    return {"translation": _text(entry), "locked": bool(entry.get("locked")),
            "type": entry.get("type") or "other",
            "source": entry.get("source") or None}


def _key(view: dict) -> tuple:
    """What counts as a change: rendering, lock and type (not provenance)."""
    return view["translation"], view["locked"], view["type"]


def versions(job, locale: str) -> List[dict]:
    """Every frozen version, newest first: when, who, why, how many terms,
    and what changed from the version before."""
    out, previous = [], None
    for version in numbers(job, locale):
        meta, terms = load(job, locale, version)
        counts = None
        if previous is not None:
            counts = {k: len(rows)
                      for k, rows in diff_terms(previous, terms).items()}
        path = frozen_path(_s3(job), locale, version)
        out.append({
            "version": version,
            # G1 (the first, or a later version of the sources) | post-edit
            "made_by": meta.get("frozen_at_gate") or "G1",
            "at": meta.get("at") or datetime.fromtimestamp(
                path.stat().st_mtime, timezone.utc).isoformat(
                    timespec="seconds"),
            "approved_by": meta.get("approved_by"),
            "session_id": meta.get("session_id"),
            "based_on": meta.get("based_on"),
            "source_version": meta.get("source_version"),
            "terms": len(terms),
            "changes": counts,
        })
        previous = terms
    return list(reversed(out))


def diff(job, locale: str, older: int, newer: int) -> Dict[str, Any]:
    _, a = load(job, locale, older)
    _, b = load(job, locale, newer)
    return {"locale": locale, "from": older, "to": newer, **diff_terms(a, b)}


def term_history(job, locale: str, term: str) -> List[dict]:
    """One term in every version, oldest first (None: not in that one)."""
    key = term.strip().lower()
    out = []
    for version in numbers(job, locale):
        _, terms = load(job, locale, version)
        hit = _lower(terms).get(key)
        out.append({"version": version,
                    "entry": _view(hit[1]) if hit else None})
    if not any(row["entry"] for row in out):
        raise HistoryError(f"{term!r} is in no glossary version of {locale}")
    return out


# ------------------------------------------------------------- restore

def restore_plan(job, locale: str, from_version: int,
                 terms: List[str]) -> Tuple[int, List[dict]]:
    """What restoring `terms` to their value in `from_version` means
    against the newest version: per term, `change` (set the old
    rendering), `readd` (it was removed since) or `remove` (it was added
    since). Returns (newest version, plan); terms already equal are left
    out, and a term in neither version is refused."""
    latest = latest_version(_s3(job), locale)
    if not latest:
        raise HistoryError("the glossary is not locked yet (G1): edit the "
                           "staged glossary instead")
    if from_version >= latest:
        raise HistoryError(f"restore from an earlier version than the "
                           f"newest (v{latest})")
    if not terms:
        raise HistoryError("choose the terms to restore")
    _, old_terms = load(job, locale, from_version)
    _, now_terms = load(job, locale, latest)
    old, now = _lower(old_terms), _lower(now_terms)
    plan = []
    for term in dict.fromkeys(t.strip() for t in terms if t.strip()):
        key = term.lower()
        was, cur = old.get(key), now.get(key)
        if was is None and cur is None:
            raise HistoryError(f"{term!r} is in neither v{from_version} nor "
                               f"v{latest}")
        if was is None:
            plan.append({"term": cur[0], "action": "remove",
                         "old": None, "current": _view(cur[1])})
        elif cur is None:
            plan.append({"term": was[0], "action": "readd",
                         "old": _view(was[1]), "current": None,
                         "entry": was[1]})
        elif _text(was[1]) != _text(cur[1]):
            plan.append({"term": cur[0], "action": "change",
                         "old": _view(was[1]), "current": _view(cur[1])})
    if not plan:
        raise HistoryError(f"the chosen terms are the same in v{from_version} "
                           f"and v{latest}: nothing to restore")
    return latest, plan


def restore_finding(row: dict, from_version: int, latest: int) -> dict:
    """The finding a restore session shows on a term."""
    if row["action"] == "remove":
        message = (f"restore v{from_version}: this term was added after "
                   f"v{from_version}, so restoring removes it")
    elif row["action"] == "readd":
        message = (f"restore v{from_version}: removed after v{from_version}; "
                   f"restoring adds it back as {row['old']['translation']!r}")
    else:
        message = (f"restore v{from_version}: {row['old']['translation']!r} "
                   f"in v{from_version}, {row['current']['translation']!r} "
                   f"in v{latest}")
    return {"bug_type": "glossary_restore", "severity": "medium",
            "message": message, "evidence": "",
            "suggested_fix": (row["old"] or {}).get("translation"),
            "source": "history"}


# -------------------------------------------- the check at a later G1

def _decisions(job) -> Dict[str, Any]:
    path = _s3(job) / DECISIONS_FILE
    rnd = (job._round() or {}).get("n", 0)
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("round") == rnd:
            return data
    return {"round": rnd, "decisions": {}}


def _write_decisions(job, data: Dict[str, Any]) -> None:
    path = _s3(job) / DECISIONS_FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(path)


def _staged_path(job, locale: str) -> Path:
    return _s3(job) / f"t1.{locale}.staged.json"


def locked_changes(job, locale: str) -> List[dict]:
    """Locked terms of the newest version whose rendering the staged
    glossary would change at this G1, each with its decision (None while
    undecided). Empty unless G1 is pending over a frozen version."""
    if job.approved("G1"):
        return []
    latest = latest_version(_s3(job), locale)
    staged_path = _staged_path(job, locale)
    if not latest or not staged_path.exists():
        return []
    _, frozen = load(job, locale, latest)
    staged = _lower(json.loads(staged_path.read_text(encoding="utf-8"))
                    .get("terms") or {})
    decided = _decisions(job)["decisions"].get(locale, {})
    out = []
    for name, entry in frozen.items():
        if not entry.get("locked"):
            continue
        hit = staged.get(name.lower())
        now = hit[1] if hit else None
        if now is not None and _text(now) == _text(entry) and now.get("locked"):
            continue
        becomes = _text(now) if now is not None else None
        decision = decided.get(name.lower())
        if decision and decision["decision"] == "accept" \
                and decision["value"] != becomes:
            decision = None                   # accepted something else
        out.append({"term": name, "locale": locale, "version": latest,
                    "locked": _text(entry),
                    "becomes": becomes,
                    "unlocked": bool(now is not None and not now.get("locked")),
                    "from": (now or {}).get("source") or None,
                    "decision": decision})
    return sorted(out, key=lambda r: r["term"])


def all_locked_changes(job) -> List[dict]:
    return [row for locale in job._intake().target_locales
            for row in locked_changes(job, locale)]


def decide(job, locale: str, term: str, decision: str,
           by: Optional[str]) -> dict:
    """keep: put the locked rendering back in the staged glossary.
    accept: approve the change; G1 will freeze the new rendering."""
    if decision not in ("keep", "accept"):
        raise HistoryError("decide keep or accept")
    rows = {r["term"].lower(): r for r in locked_changes(job, locale)}
    row = rows.get(term.strip().lower())
    if row is None:
        raise HistoryError(f"{term!r} is not a locked term this G1 changes")
    if decision == "keep":
        latest = latest_version(_s3(job), locale)
        _, frozen = load(job, locale, latest)
        name, entry = _lower(frozen)[row["term"].lower()]
        path = _staged_path(job, locale)
        payload = json.loads(path.read_text(encoding="utf-8"))
        terms = {k: v for k, v in (payload.get("terms") or {}).items()
                 if k.lower() != name.lower()}
        terms[name] = {**entry, "carried_from": f"v{latest}"}
        payload["terms"] = terms
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    data = _decisions(job)
    data["decisions"].setdefault(locale, {})[row["term"].lower()] = {
        "term": row["term"], "decision": decision,
        "value": row["locked"] if decision == "keep" else row["becomes"],
        "was": row["locked"], "by": by, "at": _now()}
    _write_decisions(job, data)
    from . import glossary_log
    glossary_log.append(
        job, f"locked_change_{'kept' if decision == 'keep' else 'accepted'}",
        by=by, locale=locale, term=row["term"], locked=row["locked"],
        becomes=row["becomes"], came_from=row["from"])
    return data["decisions"][locale][row["term"].lower()]


def blockers(job) -> List[str]:
    """G1 blockers: one sentence for the undecided locked-term changes."""
    pending = [r for r in all_locked_changes(job) if r["decision"] is None]
    if not pending:
        return []
    sample = "; ".join(
        f"{r['term']} ({r['locale']}): {r['locked']!r} → "
        + (repr(r["becomes"]) if r["becomes"] is not None else "removed")
        for r in pending[:3])
    more = f" and {len(pending) - 3} more" if len(pending) > 3 else ""
    return [f"{len(pending)} locked glossary term(s) would change at this "
            f"approval: {sample}{more}. Keep the locked rendering or accept "
            f"the change for each in Glossary history."]
