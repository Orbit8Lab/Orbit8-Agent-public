"""Post-editing sessions to and from files (stage 6 — docs/POST_EDITING.md
D19).

Formats, all reusing the pipeline's own readers and writers:

* **xlsx PE form** — `pe_form.emit_pe_form` (the MTPE form vendors already
  know: StringID, Source, Target_MT, PE_Decision, PE_Modification, …),
  PRE-FILLED with the session's progress (decisions, notes; Target_MT is
  the current text), plus the Orbit8_* columns that make the round trip
  exact: `Orbit8_ID` (the string's uid), `Orbit8_Version` (the segment
  version exported), `Orbit8_Status`, `Orbit8_Session`, `Orbit8_MT` (the
  machine text) and, for glossary sessions, added / type / resolution.
  Filled LQA PE forms (Target_Suggested / Keep-as-it-is) are read too.
* **bilingual jsonl** — the pipeline's record shape (`key`,
  `source_language`, `target_language`, `source_text`, `target_text`) plus
  `uid` and `status`; one line per game key.
* **.po** — read with `exports.read_po_entries`; delivered with
  `po_patch.deliver_from_review`, which patches only decided msgstr lines
  and runs the .po sanity checks.

Identity: a row is matched to its string by `Orbit8_ID`, else by a game
key (StringID may list several, `;`-separated, as the .po delivery
expects), else by unique source text. A row exported at one version and
imported after someone else changed that string is a conflict, not an
overwrite. A file from ANOTHER session restores its progress into the
strings still untouched here (a half-done session carried to a new one).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from ..pe_form import emit_pe_form
from ..standards import MTPE_DECISIONS

#: Extra columns appended to the PE form; the importer reads them back.
#: The first three make a vendor round trip exact; the rest carry what a
#: half-done session needs to come back whole, in this session or a new
#: one: which session wrote the file, the machine translation the editor
#: started from (so "changed" is visible), and the glossary-session
#: details (an editor's added term, its type, a settled conflict).
ID_COL, VERSION_COL, STATUS_COL = "Orbit8_ID", "Orbit8_Version", "Orbit8_Status"
SESSION_COL, MT_COL = "Orbit8_Session", "Orbit8_MT"
ADDED_COL, TYPE_COL, RESOLUTION_COL = ("Orbit8_Added", "Orbit8_TermType",
                                       "Orbit8_Resolution")
EXTRA_COLUMNS = (ID_COL, VERSION_COL, STATUS_COL, SESSION_COL, MT_COL,
                 ADDED_COL, TYPE_COL, RESOLUTION_COL)
FORMATS = ("xlsx", "jsonl", "po")
IMPORT_SUFFIXES = (".xlsx", ".jsonl", ".po")
#: The extra PE_Decision a glossary session's form offers: drop the term.
REMOVE_DECISION = "Remove Term"
#: How a decided segment is pre-filled in the exported form. Target_MT is
#: the segment's CURRENT text, so "Accept Translation" keeps exactly it.
#: Drafts and untouched strings have no decision: a draft comes back as a
#: draft through Orbit8_Status.
DECISION_OF = {"confirmed": "Accept Translation",
               "rejected": "Reject&Cannot Answer",
               "removed": REMOVE_DECISION}
#: Statuses an imported row can carry. `draft` keeps text undecided.
ROW_DECISIONS = ("confirmed", "rejected", "removed", "draft")


class FileError(ValueError):
    """A file that cannot be read as a post-editing file."""


# ------------------------------------------------------------------ export

def _string_id(segment: dict) -> str:
    return ";".join(segment.get("keys") or []) or segment["uid"]


def form_rows(segments: List[dict], *, session_id: Optional[str] = None,
              kind: str = "sentence") -> List[Dict[str, str]]:
    """One form row per segment, pre-filled with its progress."""
    glossary = kind == "glossary"
    return [{
        "StringID": _string_id(s),
        "Source": s.get("original_source") or s["source"],
        "Target_MT": s["target"],
        "PE_Decision": DECISION_OF.get(s["status"], ""),
        "PE_Note": s.get("note") or "",
        ID_COL: s["uid"],
        VERSION_COL: str(s["version"]),
        STATUS_COL: s["status"],
        SESSION_COL: session_id or "",
        MT_COL: s.get("mt_target") or "",
        ADDED_COL: "yes" if s.get("added") else "",
        TYPE_COL: (s.get("domain") or "") if glossary else "",
        RESOLUTION_COL: s.get("resolution") or "",
    } for s in segments]


def export_xlsx(segments: List[dict], path: Path, *,
                session_id: Optional[str] = None,
                kind: str = "sentence") -> Path:
    """The MTPE form with the session's progress filled in: decisions,
    notes, current text (Target_MT) beside the machine text (Orbit8_MT).
    Import it back here, into a new session, or send it to a vendor —
    they finish only the rows without a decision."""
    dropdowns = ({"PE_Decision": (*MTPE_DECISIONS, REMOVE_DECISION)}
                 if kind == "glossary" else None)
    emit_pe_form(Path(path), "mtpe",
                 form_rows(segments, session_id=session_id, kind=kind),
                 extra_columns=EXTRA_COLUMNS, prefilled=True,
                 dropdowns=dropdowns)
    return Path(path)


def export_jsonl(segments: List[dict], path: Path, *, source_lang: str,
                 locale: str, session_id: Optional[str] = None,
                 kind: str = "sentence") -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    glossary = kind == "glossary"
    with path.open("w", encoding="utf-8") as fh:
        for s in segments:
            record = {
                "uid": s["uid"],
                "source_language": source_lang, "target_language": locale,
                "source_text": s.get("original_source") or s["source"],
                "target_text": s["target"], "status": s["status"],
                "mt_text": s.get("mt_target") or "",
                "version": s["version"], "session": session_id,
                "note": s.get("note") or None}
            if glossary:
                record.update(added=bool(s.get("added")),
                              type=s.get("domain") or None,
                              resolution=s.get("resolution") or None)
            for key in (s.get("keys") or [s["uid"]]):
                fh.write(json.dumps({"key": key, **record},
                                    ensure_ascii=False) + "\n")
    return path


def delivery_review(segments: List[dict], path: Path) -> Path:
    """A review workbook `po_patch.deliver_from_review` reads: one row per
    CONFIRMED string, accepted as its post-edited target."""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["StringID", "Source", "Target_MT", "PE_Decision",
               "PE_Modification", "PE_Note", "PE_Query"])
    for s in segments:
        if s["status"] == "confirmed":
            ws.append([_string_id(s), s.get("original_source") or s["source"],
                       s["target"], "Accept Translation", "", s.get("note") or "",
                       ""])
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return Path(path)


# ------------------------------------------------------------------ import

@dataclass
class ImportRow:
    line: int
    target: str
    #: confirmed | rejected | removed | draft | None (no decision: skipped)
    decision: Optional[str]
    uid: Optional[str] = None
    keys: List[str] = field(default_factory=list)
    source: Optional[str] = None
    version: Optional[int] = None
    note: Optional[str] = None
    problem: Optional[str] = None
    #: The session that wrote the file (Orbit8_Session); None for a file
    #: from elsewhere or from before the column existed.
    session: Optional[str] = None
    #: Glossary sessions: a term an editor added (create it if missing),
    #: its type, and how its conflict was settled.
    added: bool = False
    term_type: Optional[str] = None
    resolution: Optional[str] = None


def _cell(value) -> str:
    return "" if value is None else str(value)


def _yes(text: str) -> bool:
    return text.strip().lower() in ("yes", "y", "true", "1")


def read_xlsx(path: Path) -> List[ImportRow]:
    from openpyxl import load_workbook
    try:
        wb = load_workbook(Path(path), read_only=True, data_only=True)
    except Exception as err:                            # noqa: BLE001
        raise FileError(f"not a readable xlsx: {err}") from None
    ws = wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    header = [_cell(h).strip() for h in next(rows, [])]
    col = {name: i for i, name in enumerate(header) if name}
    if "PE_Decision" not in col or not ({"StringID", ID_COL} & set(col)):
        raise FileError("not a post-editing form: it needs a PE_Decision "
                        "column and StringID or Orbit8_ID")

    def get(row, name) -> str:
        i = col.get(name)
        return _cell(row[i]).strip("\n") if i is not None and i < len(row) else ""

    out: List[ImportRow] = []
    for n, row in enumerate(rows, start=2):
        if not any(_cell(v).strip() for v in row):
            continue
        decision_text = get(row, "PE_Decision").strip().lower()
        modification = get(row, "PE_Modification")
        query, note = get(row, "PE_Query"), get(row, "PE_Note")
        version = get(row, VERSION_COL).strip()
        item = ImportRow(
            line=n, target="", decision=None,
            uid=get(row, ID_COL).strip() or None,
            keys=[k.strip() for k in get(row, "StringID").replace("::", ";")
                  .split(";") if k.strip()],
            source=get(row, "Source") or None,
            version=int(version) if version.isdigit() else None,
            note="\n".join(x for x in (note.strip(), query.strip()) if x) or None,
            session=get(row, SESSION_COL).strip() or None,
            added=_yes(get(row, ADDED_COL)),
            term_type=get(row, TYPE_COL).strip() or None,
            resolution=get(row, RESOLUTION_COL).strip() or None)
        if not decision_text:
            # No decision. Text typed into PE_Modification, or a string the
            # export marked as a draft, comes back as a draft: kept, not
            # final. Anything else is simply not reviewed yet.
            if modification.strip():
                item.decision, item.target = "draft", modification
            elif get(row, STATUS_COL).strip().lower() == "draft" and \
                    get(row, "Target_MT").strip():
                item.decision, item.target = "draft", get(row, "Target_MT")
        elif "cannot answer" in decision_text:
            item.decision = "rejected"
            item.target = get(row, "Target_MT") or get(row, "Target_Original")
        elif "remove" in decision_text:                   # glossary: drop it
            item.decision = "removed"
            item.target = get(row, "Target_MT")
        elif "modification" in decision_text:
            if modification.strip():
                item.decision, item.target = "confirmed", modification
            else:
                item.problem = "Reject&Modification with an empty PE_Modification"
        elif "keep" in decision_text:                     # LQA: keep original
            item.decision = "confirmed"
            item.target = get(row, "Target_Original") or get(row, "Target_MT")
        elif decision_text.startswith("accept"):
            item.decision = "confirmed"
            item.target = (get(row, "Target_Suggested")
                           if "suggested" in decision_text
                           else "") or get(row, "Target_MT")
        else:
            item.problem = f"unknown PE_Decision {decision_text!r}"
        if item.decision == "confirmed" and not item.target.strip():
            item.decision, item.problem = None, "accepted an empty translation"
        out.append(item)
    return out


def read_jsonl(path: Path) -> List[ImportRow]:
    out: List[ImportRow] = []
    with Path(path).open(encoding="utf-8") as fh:
        for n, line in enumerate(fh, start=1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                raise FileError(f"line {n} is not JSON") from None
            if not isinstance(rec, dict) or "target_text" not in rec:
                raise FileError(f"line {n} has no target_text")
            status = rec.get("status") or "confirmed"
            version = rec.get("version")
            out.append(ImportRow(
                line=n, target=str(rec["target_text"]),
                decision=status if status in ROW_DECISIONS else None,
                uid=rec.get("uid"), keys=[rec["key"]] if rec.get("key") else [],
                source=rec.get("source_text"), note=rec.get("note"),
                version=version if isinstance(version, int) else None,
                session=rec.get("session") or None,
                added=bool(rec.get("added")),
                term_type=rec.get("type") or None,
                resolution=rec.get("resolution") or None))
    return out


def read_po(path: Path) -> List[ImportRow]:
    from ..exports import read_po_entries
    try:
        entries = read_po_entries(Path(path))
    except Exception as err:                            # noqa: BLE001
        raise FileError(f"not a readable .po: {err}") from None
    return [ImportRow(line=n, target=msgstr,
                      decision="confirmed" if msgstr.strip() else None,
                      keys=[key], source=msgid)
            for n, (key, msgid, msgstr, _loc) in enumerate(entries, start=1)]


def read_any(path: Path) -> List[ImportRow]:
    suffix = Path(path).suffix.lower()
    reader = {".xlsx": read_xlsx, ".jsonl": read_jsonl, ".po": read_po}.get(suffix)
    if reader is None:
        raise FileError(f"unsupported file type {suffix!r}; use "
                        f"{', '.join(IMPORT_SUFFIXES)}")
    rows = reader(path)
    if not rows:
        raise FileError("the file has no rows")
    return rows


def segments_from_file(path: Path) -> List[dict]:
    """A standalone session's segments: one per distinct (source, target),
    with every key that shares it (as the pipeline dedups)."""
    rows = read_any(path)
    merged: Dict[Tuple[str, str], dict] = {}
    for row in rows:
        source = (row.source or "").strip("\n")
        if not source.strip():
            continue
        target = row.target or ""
        seg = merged.get((source, target))
        if seg is None:
            seg = merged[(source, target)] = {
                "uid": row.uid or f"f{len(merged):05d}", "source": source,
                "original_source": None, "keys": [], "context": None,
                "domain": None, "mt_target": target, "mtpe_reason": None,
                "findings": []}
        seg["keys"].extend(k for k in row.keys if k not in seg["keys"])
    if not merged:
        raise FileError("no rows with source text")
    from .source import with_families
    return with_families(list(merged.values()))


# ------------------------------------------------------------- apply import

def _source_of(segment: dict) -> str:
    return segment.get("original_source") or segment["source"]


def _foreign(row: ImportRow, session_id: Optional[str]) -> bool:
    """The row was written by ANOTHER session (a restore or a reuse), so
    its version numbers say nothing about this one."""
    return bool(row.session and session_id and row.session != session_id)


def match_rows(rows: List[ImportRow], segments: List[dict], *,
               session_id: Optional[str] = None
               ) -> Tuple[List[Tuple[ImportRow, dict]], List[dict]]:
    """Pair rows with segments: uid, else any game key, else unique source.

    A uid is a string's id within ONE job, so a row from another session
    (possibly another job) is held to its uid only when the source text
    agrees; otherwise its game key or source decides."""
    by_uid = {s["uid"]: s for s in segments}
    by_key: Dict[str, dict] = {}
    for s in segments:
        for k in s.get("keys") or []:
            by_key.setdefault(k, s)
    by_source: Dict[str, List[dict]] = {}
    for s in segments:
        by_source.setdefault(_source_of(s), []).append(s)
    pairs, unmatched = [], []
    for row in rows:
        seg = by_uid.get(row.uid) if row.uid else None
        if seg is not None and _foreign(row, session_id) and \
                row.source is not None and \
                row.source.strip() != _source_of(seg).strip():
            seg = None
        if seg is None:
            seg = next((by_key[k] for k in row.keys if k in by_key), None)
        if seg is None and row.source is not None:
            same = by_source.get(row.source) or []
            seg = same[0] if len(same) == 1 else None
        if seg is None:
            unmatched.append({"line": row.line, "id": row.uid or ";".join(row.keys)})
        else:
            pairs.append((row, seg))
    return pairs, unmatched


#: Where each applied decision is counted in the import result.
_COUNTED = {"confirmed": "confirmed", "rejected": "rejected",
            "removed": "removed", "draft": "restored_drafts"}


def apply_rows(rows: List[ImportRow], segments: List[dict], *,
               save: Callable[..., dict], filename: str,
               session_id: Optional[str] = None, kind: str = "sentence",
               add_term: Optional[Callable[[ImportRow], dict]] = None) -> dict:
    """Turn decided rows into revisions (origin `import`).

    `save(segment, target=, status=, note=, resolution=, origin_detail=)`
    performs one save and raises on refusal; a confirmation the store
    refuses (a HIGH QA finding without a note, an unsettled glossary
    conflict) is kept as a draft so the vendor's text is never lost.

    A row from this session (or from a file without Orbit8_Session) that
    was exported at one version and changed here since is a conflict. A
    row from ANOTHER session — restoring half-done work into a new one —
    is applied to strings still untouched here; one already edited here
    differently is a conflict, and so is one whose source text changed.
    `add_term(row)` (glossary sessions) creates a term an editor had
    added that this session does not have yet, and returns its segment."""
    pairs, unmatched = match_rows(rows, segments, session_id=session_id)
    result = {"confirmed": 0, "rejected": 0, "removed": 0,
              "restored_drafts": 0, "added": 0, "drafts": [], "unchanged": 0,
              "undecided": 0, "unmatched": [], "conflicts": [],
              "problems": [{"line": r.line, "problem": r.problem}
                           for r in rows if r.problem]}
    missing = {u["line"] for u in unmatched}
    created = set()                   # segments this import just added
    for row in rows:
        if row.line not in missing:
            continue
        if (row.added and row.decision and kind == "glossary"
                and add_term is not None and row.source and row.target.strip()):
            try:
                segment = add_term(row)
                created.add(segment["id"])
                pairs.append((row, segment))
                result["added"] += 1
                continue
            except Exception as err:                    # noqa: BLE001
                result["conflicts"].append({"line": row.line,
                                            "uid": row.uid or row.source,
                                            "reason": str(err)})
                continue
        result["unmatched"].append({"line": row.line,
                                    "id": row.uid or ";".join(row.keys)})
    seen: Dict[int, ImportRow] = {}
    clashing = set()
    for row, seg in pairs:
        if row.decision is None:
            continue
        prior = seen.get(seg["id"])
        if prior and (prior.decision, prior.target) != (row.decision, row.target):
            clashing.add(seg["id"])
        seen[seg["id"]] = row
    for row, seg in pairs:
        if row.decision is None:
            if not row.problem:
                result["undecided"] += 1
            continue
        if seg["id"] in clashing:
            result["conflicts"].append({"line": row.line, "uid": seg["uid"],
                                        "reason": "rows in the file disagree"})
            continue
        if seen.get(seg["id"]) is not row:
            continue                                     # duplicate row
        if row.decision == "removed" and kind != "glossary":
            result["problems"].append({
                "line": row.line,
                "problem": "only glossary terms can be removed"})
            continue
        foreign = _foreign(row, session_id)
        if row.decision in ("confirmed", "draft") or (foreign and row.target):
            target = row.target
        else:
            target = seg["target"]
        note_kept = row.note is None or row.note == (seg.get("note") or None)
        if seg["status"] == row.decision and seg["target"] == target \
                and note_kept:
            result["unchanged"] += 1
            continue
        if row.decision == "draft" and seg["target"] == target and note_kept \
                and seg["status"] in ("untouched", "draft"):
            result["unchanged"] += 1                     # nothing to keep
            continue
        if foreign:
            if row.source is not None and \
                    row.source.strip() != _source_of(seg).strip():
                result["conflicts"].append({
                    "line": row.line, "uid": seg["uid"],
                    "reason": "the source text is different here"})
                continue
            if seg["status"] != "untouched" and seg["id"] not in created:
                result["conflicts"].append({
                    "line": row.line, "uid": seg["uid"],
                    "reason": "already edited in this session"})
                continue
        elif (row.version is not None and row.version != seg["version"]
                and seg["target"] != row.target):
            if row.decision == "draft":
                result["undecided"] += 1    # a stale draft decides nothing
                continue
            result["conflicts"].append({
                "line": row.line, "uid": seg["uid"],
                "reason": "changed in Orbit8 since the file was exported"})
            continue
        detail = {"file": filename, "line": row.line}
        if foreign:
            detail["from_session"] = row.session
        try:
            save(seg, target=target, status=row.decision, note=row.note,
                 resolution=row.resolution, origin_detail=detail)
            result[_COUNTED[row.decision]] += 1
        except Exception as err:                        # noqa: BLE001
            if row.decision != "confirmed":
                result["conflicts"].append({"line": row.line, "uid": seg["uid"],
                                            "reason": str(err)})
                continue
            try:
                save(seg, target=target, status="draft", note=row.note,
                     resolution=row.resolution, origin_detail=detail)
                result["drafts"].append({"line": row.line, "uid": seg["uid"],
                                         "reason": str(err)})
            except Exception as err2:                   # noqa: BLE001
                result["conflicts"].append({"line": row.line, "uid": seg["uid"],
                                            "reason": str(err2)})
    return result
