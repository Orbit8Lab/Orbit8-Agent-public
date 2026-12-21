"""A client's glossary files (#143): read like source files, never skipped
silently, used at the trust the file deserves.

Reading is shared with translation memories (`reference_reading`): every
source format and .tbx, two single-language files paired by key, a flat
"term: translation" file, a .zip, and an AI-written script a person
confirms. Before this, only spreadsheets whose headers named both
languages and TBX were read; anything else sat at "pick the columns" and
its terms were skipped with no warning, so G1 locked a glossary without
the client's terms.

Now:

- **Never silent.** A glossary file that is not usable (waiting on
  columns, its other file, an AI reading or its confirmation; unreadable;
  or with no terms for the job's languages) is a G1 blocker, until it is
  fixed or a person chooses **Ignore this file**, which is recorded.
- **Trust per file.** ``locked`` (default): terms are locked T1, enforced
  on every string. ``preferred``: terms enter the staged glossary unlocked
  (a suggestion a person approves at G1). ``dnt``: every term stays as
  written in every language (a list of names or brands; one column is
  enough). ``forbidden``: the renderings must never appear (a list in one
  target language is banned everywhere in it).
- **Status per row.** A status column (forbidden, do not translate,
  preferred, approved, 禁用, 不翻译…) decides a row in a locked or
  preferred file.
- **Conflicts.** Two files giving one term different translations are
  reported, per file and as G1 health warnings, instead of the later file
  winning unseen.
- **Coverage.** How many of a file's terms occur in this job's source.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import reference_reading as rr
from .reference_reading import ReadError
from .references import row_case, row_status

TRUST = ("locked", "preferred", "dnt", "forbidden")
DEFAULT_TRUST = "locked"
SAMPLE = 5
#: Statuses a glossary file can be used in (a source side is used through
#: its partner).
USABLE = ("ok", "source_side")


def trust_of(entry: dict) -> str:
    return entry.get("trust") or DEFAULT_TRUST


def kind_of(entry: dict, pair: Optional[dict] = None) -> str:
    """locked · preferred · dnt · forbidden, for one row: a dnt or
    forbidden file decides every row; otherwise the row's own status,
    then the file's trust."""
    trust = trust_of(entry)
    if trust in ("dnt", "forbidden"):
        return trust
    return row_status((pair or {}).get("status")) or trust


def _views(refs):
    """(view, manifest entry) for every glossary file not ignored."""
    entries = {e["name"]: e for e in refs.entries() if e["kind"] == "glossary"}
    for view in rr.read_entries(refs, "glossary"):
        entry = entries.get(view.name, {})
        if not entry.get("ignored"):
            yield view, entry


def listed(refs, view: rr.View, entry: dict) -> List[str]:
    """The terms of a dnt or forbidden list, however it was read: the
    source side of its pairs, a single-language file, or the first (or
    mapped source) column of a one-column sheet."""
    if any(view.pairs.values()):
        side = "target" if trust_of(entry) == "forbidden" else "source"
        return sorted({p[side] for rows in view.pairs.values() for p in rows})
    if view.side is not None:
        return sorted({t.strip() for t in view.side.texts.values()
                       if t.strip()})
    from . import source_formats as sf
    path = refs.path_of(entry)
    if path.suffix.lower() not in sf.TABULAR:
        return []
    mapping = entry.get("mapping") or {}
    try:
        sheets = sf.sheets_of(path)
    except Exception:                                  # noqa: BLE001
        return []
    rows = sheets.get(mapping.get("sheet")) or next(iter(sheets.values()), [])
    header_row = int(mapping.get("header_row") or 1)
    headers = sf.headers_of(rows, header_row) if rows else []
    col = headers.index(mapping["source"]) if mapping.get("source") in headers else 0
    return sorted({r[col].strip() for r in rows[header_row:]
                   if col < len(r) and r[col].strip()
                   and len(r[col].strip()) <= 80})


def _list_locale(refs, view: rr.View, entry: dict) -> Optional[str]:
    """The language a one-language forbidden list is in: what a person
    said, what was detected, or the job's only target."""
    lang = entry.get("lang") or (view.side.lang if view.side else None)
    if lang:
        return lang
    return refs.locales[0] if len(refs.locales) == 1 else None


def terms(refs, locale: str) -> Dict[str, List[dict]]:
    """term → every client entry for it in `locale`, newest file last:
    [{file, name, translation, type, note, locked, dnt}]. Ignored and
    unusable files give none; forbidden rows are not terms
    (`forbidden`). A do-not-translate term's translation is itself."""
    out: Dict[str, List[dict]] = {}
    for view, entry in _views(refs):
        if trust_of(entry) == "dnt" and not view.pairs.get(locale):
            for term in listed(refs, view, entry):
                out.setdefault(term, []).append({
                    "file": view.file, "name": view.name,
                    "translation": term, "type": None, "note": None,
                    "locked": True, "dnt": True})
            continue
        if view.status != "ok":
            continue
        for pair in view.pairs.get(locale, []):
            kind = kind_of(entry, pair)
            if kind == "forbidden":
                continue
            dnt = kind == "dnt"
            out.setdefault(pair["source"], []).append({
                "file": view.file, "name": view.name,
                "translation": pair["source"] if dnt else pair["target"],
                "type": pair.get("type"), "note": pair.get("note"),
                "locked": kind in ("locked", "dnt"), "dnt": dnt,
                "case": row_case(pair.get("status"))})
    return out


def forbidden(refs, locale: str) -> List[dict]:
    """Renderings that must never appear in `locale`: [{term, text, file,
    note}]. `term` is the source term the rendering is forbidden for, or
    None when it is banned everywhere (a one-language list)."""
    out: List[dict] = []
    seen = set()

    def add(term, text, view, note=None):
        if text and (term, text) not in seen:
            seen.add((term, text))
            out.append({"term": term, "text": text, "file": view.file,
                        "note": note})
    for view, entry in _views(refs):
        whole = trust_of(entry) == "forbidden"
        if whole and not any(view.pairs.values()):
            if _list_locale(refs, view, entry) == locale:
                for text in listed(refs, view, entry):
                    add(None, text, view)
            continue
        if view.status != "ok":
            continue
        for pair in view.pairs.get(locale, []):
            if kind_of(entry, pair) == "forbidden":
                add(pair["source"], pair["target"], view, pair.get("note"))
    return out


def conflicts(refs, locale: str) -> List[dict]:
    """Terms two files translate differently: [{term, renderings:
    [{file, translation}], used}] (`used` is the file whose rendering the
    staged glossary holds: the newest)."""
    out = []
    for term, found in terms(refs, locale).items():
        distinct = {f["translation"].strip() for f in found}
        if len(distinct) > 1:
            out.append({"term": term, "used": found[-1]["file"],
                        "renderings": [{"file": f["file"],
                                        "translation": f["translation"]}
                                       for f in found]})
    return out


def unapplied(job) -> List[dict]:
    """Glossary files G1 must not be approved over: [{file, status,
    reason}]. A person fixes the file or ignores it."""
    refs = job.references()
    out = []
    for view, entry in _views(refs):
        if _applies(refs, view, entry):
            continue
        out.append({"file": view.file, "status": view.status,
                    "reason": _why(view, entry)})
    return out


def _applies(refs, view: rr.View, entry: dict) -> bool:
    """Whether the file gives the job anything: terms, a source side used
    through its partner, or a dnt or forbidden list."""
    if view.status in USABLE and (view.status == "source_side"
                                  or any(view.pairs.values())):
        return True
    trust = trust_of(entry)
    if trust == "dnt":
        return bool(listed(refs, view, entry))
    if trust == "forbidden":
        return (_list_locale(refs, view, entry) in refs.locales
                and bool(listed(refs, view, entry)))
    return False


def _why(view: rr.View, entry: Optional[dict] = None) -> str:
    if (entry and trust_of(entry) == "forbidden"
            and not any(view.pairs.values())):
        return "say which language its banned words are in"
    return {
        "needs_mapping": "pick its columns",
        "needs_partner": "say which file it pairs with",
        "needs_script": "let the AI read it",
        "script_pending": "check what the AI read and confirm it",
        "empty": "it has no terms for this job's languages",
        "ok": "it has no terms for this job's languages",
    }.get(view.status, view.error or "it cannot be read")


def blockers(job) -> List[str]:
    """G1 blockers, one sentence each."""
    return [f"The client glossary {u['file']} is not applied: {u['reason']} "
            f"on Source files, or choose Ignore this file there."
            for u in unapplied(job)]


def describe(job) -> Dict[str, dict]:
    """Per glossary file: how it was read, terms per language, how many
    occur in this job's source, conflicts with other files, trust."""
    from .gate_checks import term_in_text
    refs = job.references()
    entries = {e["name"]: e for e in refs.entries() if e["kind"] == "glossary"}
    corpus = _corpus(job)
    clashes = {loc: conflicts(refs, loc) for loc in refs.locales}
    banned = {loc: forbidden(refs, loc) for loc in refs.locales}
    out: Dict[str, dict] = {}
    for view in rr.read_entries(refs, "glossary"):
        entry = entries.get(view.name, {})
        trust = trust_of(entry)
        info: Dict[str, Any] = {
            "status": view.status, "reader": view.reader, "error": view.error,
            "counts": view.counts(), "warnings": view.warnings,
            "partner": view.partner,
            "lang": view.side.lang if view.side else None,
            "sample": next(([{k: p[k] for k in ("source", "target", "type",
                                                 "note") if p.get(k)}
                             for p in rows[:SAMPLE]]
                            for rows in view.pairs.values() if rows), []),
            "script": _script_view(view.script),
            "trust": trust, "trust_by": entry.get("trust_by"),
            "ignored": bool(entry.get("ignored")),
            "ignored_by": entry.get("ignored_by")}
        if view.status == "ok":
            sources = {p["source"] for rows in view.pairs.values()
                       for p in rows}
            if corpus:
                found = [t for t in sorted(sources)
                         if any(term_in_text(t, text) for text in corpus)]
                info["occurs"] = {"terms": len(sources), "found": len(found),
                                  "missing": sorted(sources - set(found))[:8]}
            info["conflicts"] = [
                c for loc in refs.locales for c in clashes[loc]
                if any(r["file"] == view.file for r in c["renderings"])][:20]
        # What the file gives, by kind (#143): do-not-translate terms and
        # forbidden renderings are counted apart from translations.
        if trust == "dnt":
            info["dnt"] = len(listed(refs, view, entry))
        else:
            rows = [p for r in view.pairs.values() for p in r]
            info["dnt"] = len({p["source"] for p in rows
                               if kind_of(entry, p) == "dnt"})
        info["forbidden"] = sum(1 for loc in refs.locales for f in banned[loc]
                                if f["file"] == view.file)
        if not info["ignored"] and not _applies(refs, view, entry):
            info["blocks_g1"] = not job.approved("G1")
            info["reason"] = _why(view, entry)
        out[view.name] = info
    return out


def _script_view(script: Optional[dict]) -> Optional[dict]:
    if not script:
        return None
    return {k: script.get(k) for k in ("code", "count", "attempts", "checks",
                                       "confirmed_by", "confirmed_at",
                                       "origin", "sample")}


def _corpus(job) -> List[str]:
    if not job.store.exists(1, "uniques"):
        return []
    return [u.text for u in job._uniques()]


def _entry(refs, name: str) -> dict:
    return rr.entry_of(refs, name, "glossary")


def set_file(job, name: str, *, by: Optional[str],
             trust: Optional[str] = None, ignored: Optional[bool] = None,
             lang: Optional[str] = None,
             partner: Optional[str] = None) -> dict:
    """What a person decides about a glossary file. Its terms in the
    staged glossary follow (before G1)."""
    refs = job.references()
    entry = _entry(refs, name)
    changes: Dict[str, Any] = {}
    if trust is not None:
        if trust not in TRUST:
            raise ReadError(f"trust is one of {', '.join(TRUST)}")
        changes.update(trust=trust, trust_by=by)
    if ignored is not None:
        changes.update(ignored=bool(ignored), ignored_by=by if ignored else None)
    if lang:
        changes["lang"] = lang
    if partner:
        _entry(refs, partner)
        changes["partner"] = partner
    if not changes:
        return entry
    if job.approved("G1"):
        raise ReadError("G1 is approved, so the glossary is locked")
    # The file's terms are merged again with the new settings.
    changes["applied"] = []
    return refs._update(entry["name"], **changes)


def client_terms(refs) -> List[str]:
    """Every term the client's glossaries decide, any language: what the
    terminologist is told not to extract again."""
    out = set()
    for locale in refs.locales:
        out |= set(terms(refs, locale))
    return sorted(out)
