"""Reading a job's segments to start a post-editing session.

Read-only on purpose, and without `RunDB`: opening `RunDB` runs its schema
migration (a write) on a database the pipeline worker may be using, and
importing the controller would cross the PE/agent boundary. A read-only
SQLite URI never writes and never creates a missing file.
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple

#: scope → run-DB statuses a session takes in.
#: mtpe_queue = what the pipeline routed to post-editing or LQA flagged;
#: all = every string that has a machine target;
#: version = the strings the job's current version of the sources added,
#: changed or brought back (#125); the caller passes them as `uids`.
SCOPES: Dict[str, tuple] = {
    "mtpe_queue": ("mtpe", "flagged"),
    "all": ("accepted", "mtpe", "flagged"),
    "version": ("accepted", "mtpe", "flagged"),
}


class SourceError(ValueError):
    """The job has nothing to post-edit for this locale/scope."""


# ------------------------------------------------------ earlier work (#175)

#: Where a string's or term's translation came from before this session,
#: when it was not translated fresh for this job:
#: locked = shipped, client-approved text (a locked TM file, a client
#:   glossary file); confirmed = a person already confirmed it in this job
#:   (post-editing written back, a term approved in a glossary version);
#: tm = a translation memory (an uploaded TM file at reuse or post-edit
#:   trust, the job TM, a client glossary file of preferred terms);
#: previous = the translations the source file already held;
#: memory = the glossary approved in an earlier job of the game.
PRIORS = ("locked", "confirmed", "tm", "previous", "memory")
PRIOR_LABELS = {"locked": "Locked earlier", "confirmed": "Confirmed earlier",
                "tm": "From TM", "previous": "Already translated",
                "memory": "Earlier job"}

#: run-DB resolution → prior.
_RESOLUTION_PRIOR = {
    "tm_locked": "locked", "post-edited": "confirmed",
    "tm_reuse": "tm", "tm_post_edit": "tm", "reuse": "tm",
    "existing": "previous", "external": "previous",
}
_LEVEL = {"locked": "locked TM", "reuse": "TM", "post_edit": "TM to check"}
_MATCH = {"key": "same key", "exact": "same text",
          "normalized": "same text but spacing or placeholders"}


def _tm_applied(job_dir: Path, locale: str) -> Dict[str, dict]:
    path = Path(job_dir) / "references" / f"tm-applied.{locale}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _sentence_prior(resolution: Optional[str], applied: Optional[dict]
                    ) -> Tuple[str, Optional[str]]:
    """(prior or "", detail) of a string from its run-DB resolution and,
    for an uploaded TM file, which file and how it matched."""
    prior = _RESOLUTION_PRIOR.get(resolution or "", "")
    detail = None
    if resolution in ("tm_locked", "tm_reuse", "tm_post_edit") and applied \
            and applied.get("applied"):
        detail = (f"{applied.get('file')} ({_LEVEL.get(applied.get('level'), 'TM')}"
                  f", {_MATCH.get(applied.get('match'), applied.get('match'))})")
    elif resolution == "post-edited":
        detail = "confirmed in post-editing"
    elif resolution == "reuse":
        detail = "the job's translation memory"
    elif resolution == "existing":
        detail = "already translated in the source file"
    elif resolution == "external":
        detail = "the translation the client supplied"
    return prior, detail


def term_prior(entry: dict, which: str) -> Tuple[str, Optional[str]]:
    """(prior or "", detail) of a glossary term: a client glossary file
    (locked, or preferred), the glossary memory of an earlier job, or
    locked in the glossary this session starts from."""
    source = str(entry.get("source") or "")
    if source.startswith("client glossary "):
        name = source[len("client glossary "):]
        return ("locked", f"client glossary {name}") if entry.get("locked") \
            else ("tm", f"client glossary {name} (preferred)")
    if source.startswith("glossary memory"):
        rest = source[len("glossary memory"):].strip()
        return "memory", f"approved in {rest}" if rest else "an earlier job"
    if entry.get("locked"):
        return "confirmed", (f"locked in glossary {which}" if which.startswith("v")
                             else "locked before this glossary was approved")
    return "", None


def priors(job_dir: Path, locale: str, kind: str
           ) -> Dict[str, Tuple[str, Optional[str]]]:
    """uid → (prior, detail) for every string (kind sentence) or term (kind
    glossary, uid ``term:<term>``) of `locale` — what an older session,
    created before segments carried it, is filled in from."""
    out: Dict[str, Tuple[str, Optional[str]]] = {}
    if kind == "glossary":
        terms, which = _latest_glossary(Path(job_dir) / "s3", locale)
        for term, entry in (terms or {}).items():
            out[f"term:{term}"] = term_prior(entry, which)
        return out
    path = Path(job_dir) / "runs" / f"{locale}.db"
    if not path.is_file():
        return out
    applied = _tm_applied(job_dir, locale)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        for uid, resolution in conn.execute(
                "SELECT uid, resolution FROM segments"):
            out[uid] = _sentence_prior(resolution, applied.get(uid))
    finally:
        conn.close()
    return out


def _rows(job_dir: Path, locale: str, statuses: tuple) -> List[sqlite3.Row]:
    path = Path(job_dir) / "runs" / f"{locale}.db"
    if not path.is_file():
        raise SourceError(f"no translations for {locale} yet")
    marks = ",".join("?" * len(statuses))
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            f"SELECT uid, text, keys_json, context, domain, status, target, "
            f"resolution, findings_json FROM segments "
            f"WHERE status IN ({marks}) AND target IS NOT NULL "
            f"ORDER BY rowid", statuses).fetchall()
    finally:
        conn.close()


def job_segments(job_dir: Path, locale: str, scope: str,
                 pivot: Optional[str] = None,
                 uids: Optional[frozenset] = None) -> List[dict]:
    """The strings to post-edit in `locale`. With `pivot`, each string's
    source is shown in that language instead (its translation there), and
    the original is kept in `original_source`. A string the pivot language
    has no translation for keeps its original source."""
    if scope not in SCOPES:
        raise SourceError(f"unknown scope {scope!r}; use "
                          f"{' or '.join(SCOPES)}")
    rows = _rows(job_dir, locale, SCOPES[scope])
    if uids is not None:
        rows = [r for r in rows if r["uid"] in uids]
    if not rows:
        raise SourceError(f"nothing to post-edit for {locale} "
                          f"(scope {scope})")
    pivot_text: Dict[str, str] = {}
    if pivot:
        pivot_text = {r["uid"]: r["target"] for r in _rows(
            job_dir, pivot, SCOPES["all"]) if (r["target"] or "").strip()}
        if not pivot_text:
            raise SourceError(f"{pivot} has no translations to use as the "
                              f"source")
    applied = _tm_applied(job_dir, locale)
    return with_families([{
        "uid": r["uid"],
        "source": pivot_text.get(r["uid"], r["text"]),
        "original_source": r["text"] if r["uid"] in pivot_text else None,
        "keys": json.loads(r["keys_json"] or "[]"),
        "context": r["context"], "domain": r["domain"],
        "mt_target": r["target"] or "",
        # why it is in front of a human: the routing reason, or LQA
        "mtpe_reason": (r["resolution"] if r["status"] == "mtpe"
                        else "lqa_flagged" if r["status"] == "flagged"
                        else None),
        "findings": json.loads(r["findings_json"] or "[]"),
        **dict(zip(("prior", "prior_detail"), _sentence_prior(
            r["resolution"], applied.get(r["uid"])))),
    } for r in rows])


def with_families(segments: List[dict]) -> List[dict]:
    """Mark similar strings so the editor can show them side by side.

    Families are `templates.build_families` over the job's ORIGINAL source
    — the grouping LQA and machine translation use, so `+10 HP` / `+20 HP`
    or `Open the door.` / `Open the Door!` meet in all three places.
    Strings that differ by a WORD ("the red door") are not a family; the
    TM panel's fuzzy matches cover those.

    Adds to each segment, in place and without reordering the list:
    `family` (None for a string like no other), `family_size`, and
    `family_seq` — its position when similar strings are listed together:
    a family is pulled up to where its first member appears, members in
    file order. Nothing else changes: every segment keeps its uid, keys
    and file position (`seq`), so edits still land on that one string.
    """
    from ..templates import build_families

    families = build_families(
        [(str(i), s.get("original_source") or s["source"])
         for i, s in enumerate(segments)])
    members: Dict[int, List[int]] = {}
    for family in families:
        ids = sorted(int(m.id) for m in family.members)
        for i in ids:
            members[i] = ids
    order: List[int] = []
    placed = set()
    for i in range(len(segments)):
        if i in placed:
            continue
        for j in members.get(i, [i]):
            order.append(j)
            placed.add(j)
    for position, i in enumerate(order):
        group = members.get(i, [i])
        segments[i]["family"] = f"f{group[0]:05d}" if len(group) > 1 else None
        segments[i]["family_size"] = len(group)
        segments[i]["family_seq"] = position
    return segments


# -------------------------------------------------------------- glossary

def _latest_glossary(s3: Path, locale: str) -> Tuple[Optional[dict], str]:
    """The newest frozen glossary for `locale` (glossary.v<N>.<locale>.json),
    else the staged one before G1. Returns (terms, which)."""
    versions = []
    for path in s3.glob(f"glossary.v*.{locale}.json"):
        m = re.fullmatch(rf"glossary\.v(\d+)\.{re.escape(locale)}\.json",
                         path.name)
        if m:
            versions.append((int(m.group(1)), path))
    if versions:
        version, path = max(versions)
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("payload", {}).get("terms", {}), f"v{version}"
    staged = s3 / f"t1.{locale}.staged.json"
    if staged.is_file():
        return (json.loads(staged.read_text(encoding="utf-8"))
                .get("terms", {}), "staged")
    return None, ""


def glossary_terms(job_dir: Path, locale: str) -> Tuple[Optional[dict], str]:
    """The job's current glossary terms for `locale` (newest frozen
    version, else staged) and which one: (None, "") before there is one."""
    return _latest_glossary(Path(job_dir) / "s3", locale)


def _conflicts(s3: Path) -> Dict[str, List[dict]]:
    """Terminologist conflicts by term (lower-case), as findings."""
    path = s3 / "glossary_delta.json"
    if not path.is_file():
        return {}
    out: Dict[str, List[dict]] = {}
    for c in json.loads(path.read_text(encoding="utf-8")).get(
            "payload", {}).get("conflicts", []):
        out.setdefault(str(c.get("term", "")).lower(), []).append({
            "bug_type": "glossary_conflict", "severity": "medium",
            "message": f"{c.get('issue')}: {' / '.join(c.get('variants', []))}"
                       f". {c.get('recommendation', '')}".strip()})
    return out


def glossary_segments(job_dir: Path, locale: str,
                      pivot: Optional[str] = None) -> Tuple[List[dict], str]:
    """Glossary terms of `locale` as post-editing segments: the source term,
    its current translation as the starting target, type and context, and
    any terminologist conflict as a finding. Works before G1 (staged) and
    after (newest frozen version) — returns which one was used.

    With `pivot`, the term is shown as its translation in that language's
    glossary, original term kept in `original_source`."""
    s3 = Path(job_dir) / "s3"
    terms, which = _latest_glossary(s3, locale)
    if not terms:
        raise SourceError(f"no glossary for {locale} yet")
    pivot_terms: Dict[str, str] = {}
    if pivot:
        other, _ = _latest_glossary(s3, pivot)
        pivot_terms = {t.lower(): (e.get("translation") or "")
                       for t, e in (other or {}).items()
                       if (e.get("translation") or "").strip()}
        if not pivot_terms:
            raise SourceError(f"{pivot} has no glossary to use as the source")
    conflicts = _conflicts(s3)
    out = []
    for term, entry in terms.items():
        shown = pivot_terms.get(term.lower())
        out.append({
            "uid": f"term:{term}", "keys": [term],
            "source": shown or term,
            "original_source": term if shown else None,
            "context": entry.get("context_sample"),
            "domain": entry.get("type") or "other",
            "string_type": "term",
            "mt_target": entry.get("translation") or "",
            "mtpe_reason": "locked_term" if entry.get("locked") else None,
            "findings": conflicts.get(term.lower(), []),
            **dict(zip(("prior", "prior_detail"), term_prior(entry, which))),
        })
    # Conflicts first: they are the decisions a reviewer is here to make
    # (stable sort, so the glossary's own order holds within each group).
    out.sort(key=lambda seg: not seg["findings"])
    return out, which


def segments_using_terms(job_dir: Path, locale: str, terms: List[str],
                         *, version: Optional[int] = None) -> List[dict]:
    """Translated strings whose ORIGINAL source uses any of `terms` — the
    sentences to review after a glossary change (D12). Each carries a
    `glossary_changed` finding naming the terms it uses."""
    from ..gate_checks import term_in_text

    rows = [s for s in job_segments(job_dir, locale, "all")
            if (s["mt_target"] or "").strip()]
    out = []
    for seg in rows:
        used = [t for t in terms if term_in_text(t, seg["source"])]
        if not used:
            continue
        label = f"glossary v{version}" if version else "the glossary"
        seg["findings"] = [*seg["findings"], {
            "bug_type": "glossary_changed", "severity": "medium",
            "message": f"{label} changed: {', '.join(used)} — check this "
                       f"translation still follows it",
            "source": "glossary"}]
        seg["mtpe_reason"] = "glossary_changed"
        out.append(seg)
    return with_families(out) if out else out
