"""Previous translations as translation memory (#142).

A client's earlier translations (last release's PO files, a previous
vendor's spreadsheet, an XLIFF export, last version's JSON in two
languages) are uploaded as TM reference files (`references.py`, #59) and
read the way source files are read at intake:

1. **Built-in readers.** Formats that carry translations give pairs
   directly: .po (msgid/msgstr, via `po_file`), .xlf/.xliff (source/
   target), .tmx. Spreadsheets give pairs from their source and target
   columns, proposed from the headers; an unsure proposal waits for a
   person to pick the columns, exactly like a source sheet.
2. **Two files, one language each.** Any format the source intake reads
   (`source_formats`: JSON, YAML, .strings, Android XML, .resx,
   .properties, .po without translations, …) is one side; the source-side
   file and the translated file are paired by key, automatically when
   their languages and keys say which is which.
3. **Anything else** is read by a script the AI writes in the sandbox
   (`pair_reader`, the checked loop of #101). A person confirms what it
   read before it is used; the confirmed script is saved for the client,
   so the next file with that layout is read without AI.

Each file then gets a **trust level**, which the agent recommends and a
person confirms (only a lead may lock):

- ``locked``: shipped, client-approved text. An exact match is final:
  no AI, no post-editing; the automatic checks run and are reported only.
- ``reuse``: an exact match is used and checked by LQA like any
  translation (the behaviour before this).
- ``post_edit``: an exact match is a draft a person confirms.
- ``reference``: never used directly.

Before a language is translated, `apply` gives every string still
pending its best match: same key and same source, then the same source,
then a source that differs only in spacing, case or placeholder names
(the placeholders are carried over). A match that breaks a locked
glossary term is not used under any level: the string is translated with
the glossary and the clash is listed. Each applied string's provenance
(file, level, match) is kept in `references/tm-applied.<locale>.json`.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import references as rf
from .reference_reading import (  # noqa: F401  (the reading, shared with glossaries)
    PAIR_OVERLAP, SAMPLE, ReadError, Side, TMError, View, _langs,
    adopt_scripts, confirm_script, entry_of, layouts, read_all, write_script)

TRUST = ("locked", "reuse", "post_edit", "reference")
#: Levels whose matches are applied, strongest first.
APPLIED = ("locked", "reuse", "post_edit")
RESOLUTION = {"locked": "tm_locked", "reuse": "tm_reuse",
              "post_edit": "tm_post_edit"}
STATUS_OF = {"locked": "accepted", "reuse": "accepted", "post_edit": "mtpe"}
MATCHES = ("key", "exact", "normalized")
#: The pairs of a file whose translations clash with the locked glossary
#: above this share are a draft for a person, not a translation.
CLASH_LIMIT = 0.05
APPLIED_FILE = "tm-applied.{locale}.json"
BILINGUAL = {".po", ".xlf", ".xliff", ".tmx"}

#: Placeholders and markup, carried over when only their names differ.
_PLACEHOLDER = re.compile(
    r"\{[^{}]*\}|%(?:\d+\$)?[-+ #0]*\d*(?:\.\d+)?[sdifuxXeEgGc@]|<[^<>]+>")


# ------------------------------------------------------------ matching

def normalize(text: str) -> str:
    """Spacing, case, quote style ("Don’t"/"Don't", #167) and placeholder
    names do not make a new string."""
    from .pe.tm import fold
    return " ".join(fold(_PLACEHOLDER.sub("{}", text)).split())


def carry_placeholders(old_source: str, new_source: str,
                       target: str) -> Optional[str]:
    """The target with the old source's placeholders renamed to the new
    source's, in order. None when that cannot be done safely."""
    old, new = _PLACEHOLDER.findall(old_source), _PLACEHOLDER.findall(new_source)
    if old == new:
        return target
    if len(old) != len(new):
        return None
    mapping: Dict[str, str] = {}
    for a, b in zip(old, new):
        if mapping.setdefault(a, b) != b:
            return None
    if any(a not in target for a in mapping):
        return None
    return _PLACEHOLDER.sub(lambda m: mapping.get(m.group(0), m.group(0)),
                            target)


@dataclass
class Match:
    pair: dict
    match: str                      # key · exact · normalized
    target: str
    trust: str
    file: str


class Index:
    """The pairs of usable files for one locale, strongest trust first."""

    def __init__(self, views: List[View], trust: Dict[str, str],
                 locale: str, levels: Sequence[str] = APPLIED):
        self.layers: List[Tuple[str, str, dict, dict, dict]] = []
        order = {lvl: i for i, lvl in enumerate(levels)}
        usable = [v for v in views if v.status == "ok"
                  and trust.get(v.name) in order]
        # strongest level first; within a level, the newest file first
        for view in sorted(reversed(usable),
                           key=lambda v: order[trust[v.name]]):
            by_key, exact, norm = {}, {}, {}
            for p in view.pairs.get(locale, []):
                if p["key"]:
                    by_key.setdefault(p["key"], p)
                exact.setdefault(p["source"], p)
                norm.setdefault(normalize(p["source"]), p)
            self.layers.append((view.name, trust[view.name], by_key, exact,
                                norm))

    def find(self, text: str, keys: Sequence[str]) -> Optional[Match]:
        short = [k.split("::", 1)[-1] for k in keys] + list(keys)
        for name, trust, by_key, exact, norm in self.layers:
            for key in short:
                p = by_key.get(key)
                if p is not None and normalize(p["source"]) == normalize(text):
                    target = carry_placeholders(p["source"], text, p["target"])
                    if target is not None:
                        return Match(p, "key", target, trust, name)
            p = exact.get(text)
            if p is not None:
                return Match(p, "exact", p["target"], trust, name)
            p = norm.get(normalize(text))
            if p is not None:
                target = carry_placeholders(p["source"], text, p["target"])
                if target is not None:
                    return Match(p, "normalized", target, trust, name)
        return None

    def changed_key(self, text: str, keys: Sequence[str]) -> Optional[dict]:
        """A pair with this string's key whose source has changed since:
        context for the translator, never reused."""
        short = [k.split("::", 1)[-1] for k in keys] + list(keys)
        for _n, _t, by_key, _e, _m in self.layers:
            for key in short:
                p = by_key.get(key)
                if p is not None and normalize(p["source"]) != normalize(text):
                    return p
        return None


def clashes(source: str, target: str, locked, locale: str) -> Dict[str, str]:
    """How `target` breaks the glossary: term → what the glossary wants
    (`gate_checks.glossary_breaches`). `locked` is the job's gate config
    (`_gate`) — forms, variants, capitalization, lock level and forbidden
    renderings included, as the gate judges them (#168) — or, for older
    callers, a bare term → rendering map."""
    from .gate_checks import GateConfig, glossary_breaches
    cfg = (locked if isinstance(locked, GateConfig)
           else GateConfig(target_lang=locale, locked_terms=dict(locked)))
    return glossary_breaches(source, target, cfg)


def _gate(job, locale: str):
    """The GateConfig the job's own gate uses for `locale` (#168)."""
    from .gate_checks import GateConfig
    try:
        return job._gate_config(locale)
    except AttributeError:
        source_lang, _ = _langs(job)
        return GateConfig(source_lang=source_lang, target_lang=locale,
                          **_glossary_terms(job, locale))


def _glossary_terms(job, locale: str) -> dict:
    try:
        glossary = job._glossary(locale)
    except Exception:                                   # noqa: BLE001
        return {}
    return glossary.gate_terms() if glossary else {}


def _job_strings(job) -> List[Any]:
    if not job.store.exists(1, "uniques"):
        return []
    return job._uniques()


# ------------------------------------------------------- trust levels

def trust_of(entry: dict, recommended: Optional[str]) -> Optional[str]:
    """The level a file is used at: the confirmed one, else the agent's
    recommendation (never `locked`, which only a person chooses)."""
    return entry.get("trust") or recommended


def recommend(view: View, coverage: Dict[str, Any]) -> Optional[dict]:
    """The agent's recommended level for a readable file, with why."""
    if view.status != "ok":
        return None
    language = [w for w in view.warnings
                if w["check"] in ("target language", "target is not the source")]
    if language:
        return {"level": "reference", "reason": (
            "Its translations look wrong (" + language[0]["message"].rstrip(".")
            + "), so they are kept only as a reference.")}
    matched = coverage.get("matched", 0)
    clashed = coverage.get("clashes", 0)
    if matched and clashed / matched > CLASH_LIMIT:
        return {"level": "post_edit", "reason": (
            f"{clashed} of {matched} matching translations break locked "
            f"glossary terms, so each reused string goes to a person.")}
    return {"level": "reuse", "reason": (
        "Exact matches are reused and checked by LQA. Choose Locked if this "
        "text shipped and the client approved it, or Post-edit if its quality "
        "is unknown.")}


def describe(job, views: Optional[List[View]] = None) -> Dict[str, dict]:
    """Per TM file: how it was read, its pairs, how much of this job it
    covers, glossary clashes, the recommended and the chosen level."""
    refs = job.references()
    entries = {e["name"]: e for e in refs.entries()}
    views = read_all(job) if views is None else views
    strings = _job_strings(job)
    out: Dict[str, dict] = {}
    for view in views:
        info: Dict[str, Any] = {
            "status": view.status, "reader": view.reader, "error": view.error,
            "counts": view.counts(), "warnings": view.warnings,
            "partner": view.partner,
            "lang": view.side.lang if view.side else None,
            "sample": next(([{k: p[k] for k in ("key", "source", "target")}
                             for p in rows[:SAMPLE]]
                            for rows in view.pairs.values() if rows), []),
            "script": _script_view(view.script)}
        if view.status in ("ok", "script_pending"):
            info["coverage"] = _coverage(job, view, strings)
        rec = recommend(view, info.get("coverage") or {})
        entry = entries.get(view.name, {})
        info["recommended"] = rec
        info["trust"] = entry.get("trust")
        info["trust_by"] = entry.get("trust_by")
        info["used_as"] = (trust_of(entry, rec["level"] if rec else None)
                           if view.status == "ok" else None)
        out[view.name] = info
    return out


def _script_view(script: Optional[dict]) -> Optional[dict]:
    if not script:
        return None
    return {k: script.get(k) for k in ("code", "count", "attempts", "checks",
                                       "confirmed_by", "confirmed_at",
                                       "origin", "sample")}


def _coverage(job, view: View, strings) -> Dict[str, Any]:
    """How much of this job one file matches, and its glossary clashes."""
    out: Dict[str, Any] = {"strings": len(strings), "matched": 0,
                           "clashes": 0, "clash_examples": [],
                           **{m: 0 for m in MATCHES}, "key_changed": 0}
    if not strings:
        return out
    for locale in view.pairs:
        index = Index([view], {view.name: "reuse"}, locale, ("reuse",))
        gate = _gate(job, locale)
        for u in strings:
            found = index.find(u.text, u.keys)
            if found is None:
                if index.changed_key(u.text, u.keys):
                    out["key_changed"] += 1
                continue
            out["matched"] += 1
            out[found.match] += 1
            broken = clashes(u.text, found.target, gate, locale)
            if broken:
                out["clashes"] += 1
                if len(out["clash_examples"]) < SAMPLE:
                    out["clash_examples"].append(
                        {"source": u.text, "target": found.target,
                         "terms": broken})
    return out


def set_trust(job, name: str, trust: Optional[str], *, by: Optional[str],
              is_lead: bool) -> dict:
    refs = job.references()
    entry = _tm_entry(refs, name)
    if trust is not None and trust not in TRUST:
        raise TMError(f"trust is one of {', '.join(TRUST)}")
    if trust == "locked" and not is_lead:
        raise PermissionError("only a lead can lock a translation memory")
    return refs._update(entry["name"], trust=trust, trust_by=by)


def set_side(job, name: str, *, lang: Optional[str] = None,
             partner: Optional[str] = None) -> dict:
    """What a person says about a single-language file."""
    refs = job.references()
    entry = _tm_entry(refs, name)
    if partner:
        _tm_entry(refs, partner)
    return refs._update(entry["name"], lang=lang or entry.get("lang"),
                        partner=partner or entry.get("partner"))


def _tm_entry(refs, name: str) -> dict:
    return entry_of(refs, name, "tm")


# ------------------------------------------------------------- applying

def pairs_for_memory(job) -> Dict[str, List[dict]]:
    """locale → pairs of every readable file, for the job's TM (examples
    and consistency; exact reuse goes through `apply`). Each pair carries
    its file's trust level and whether it breaks the glossary (#166): only
    a glossary-compliant pair from a locked file may stand as QA truth,
    and a reference file's are never examples to copy."""
    views = read_all(job)
    used = {name: d["used_as"] for name, d in describe(job, views).items()}
    gates: Dict[str, Any] = {}
    out: Dict[str, List[dict]] = {}
    for view in views:
        if view.status != "ok":
            continue
        for locale, pairs in view.pairs.items():
            if locale not in gates:
                gates[locale] = _gate(job, locale)
            gate = gates[locale]
            for pair in pairs:
                out.setdefault(locale, []).append({
                    **pair, "trust": used.get(view.name) or "reference",
                    "clash": bool(clashes(pair["source"], pair["target"],
                                          gate, locale))})
    return out


def apply(job, locale: str) -> Dict[str, int]:
    """Before translating `locale`: every pending string with a match in
    a file used at locked, reuse or post-edit takes it, as that level
    says. Safe to call again. Returns counts per level, plus clashes."""
    from .gate_checks import run_gate
    views = read_all(job)
    info = describe(job, views)
    entries = {e["name"]: e for e in job.references().entries()}
    trust = {name: d["used_as"] for name, d in info.items() if d["used_as"]}
    index = Index([v for v in views if v.name in trust], trust, locale)
    counts = {lvl: 0 for lvl in APPLIED} | {"clashes": 0}
    if not index.layers:
        return counts
    # The job's own gate: forms, variants, capitalization and forbidden
    # renderings count here exactly as they do in the gate (#168).
    gate = _gate(job, locale)
    run_db = job._run_db(locale)
    provenance = _load_provenance(job, locale)
    for row in run_db.by_status("pending"):
        found = index.find(row["text"], row["keys"])
        if found is None:
            _offer_changed_key(index, row, run_db, gate, locale, provenance)
            continue
        broken = clashes(row["text"], found.target, gate, locale)
        record = {"file": found.file, "level": found.trust,
                  "match": found.match, "confirmed":
                  bool(entries.get(found.file, {}).get("trust")),
                  "previous_source": found.pair["source"]}
        if broken:
            provenance[row["uid"]] = {**record, "applied": False,
                                      "clash": broken}
            counts["clashes"] += 1
            continue
        findings = (run_gate(row["keys"][0] if row["keys"] else row["uid"],
                             row["text"], found.target, gate)
                    if found.trust == "locked" else None)
        run_db.record(row["uid"], status=STATUS_OF[found.trust],
                      target=found.target,
                      resolution=RESOLUTION[found.trust], findings=findings)
        provenance[row["uid"]] = {**record, "applied": True}
        counts[found.trust] += 1
    _save_provenance(job, locale, provenance)
    return counts


#: `RunDB.previous` resolution for an old translation found in a client
#: file under the same key (#167).
CLIENT_PREVIOUS = "client-file"


def _offer_changed_key(index: "Index", row: dict, run_db, gate, locale: str,
                       provenance: Dict[str, dict]) -> None:
    """A client file holds this string's key with a different (older)
    source: never reused, but its translation is where the translator
    starts — the same revision path a new version of the sources takes
    (#125). Not when it breaks the glossary, and never over an old
    translation the job already knows."""
    pair = index.changed_key(row["text"], row["keys"])
    if pair is None or not (pair.get("target") or "").strip():
        return
    if run_db.previous(row["uid"]) is not None:
        return
    if clashes(pair["source"], pair["target"], gate, locale):
        return
    run_db.set_previous(row["uid"], pair["target"], CLIENT_PREVIOUS,
                        pair["source"])
    provenance[row["uid"]] = {"applied": False, "match": "key_changed",
                              "previous_source": pair["source"]}


def _provenance_path(job, locale: str) -> Path:
    return (job.store.job_dir / rf.REFERENCES_DIR
            / APPLIED_FILE.format(locale=locale))


def _load_provenance(job, locale: str) -> Dict[str, dict]:
    path = _provenance_path(job, locale)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_provenance(job, locale: str, data: Dict[str, dict]) -> None:
    path = _provenance_path(job, locale)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                    encoding="utf-8")


def provenance(job, locale: str) -> Dict[str, dict]:
    """uid → where its reused translation came from (or why not)."""
    return _load_provenance(job, locale)
