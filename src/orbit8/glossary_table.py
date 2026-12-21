"""Glossary tables: the G1 review workbook, its import, and the locked table.

Before this, the glossary a human reviews and locks at G1 existed only as
JSON (`s3/t1.<locale>.staged.json`). The review workbook puts every
language side by side, one row per source term, conflicts first:

    Source term | Type | Frequency | Context | Conflict |
    <loc> proposed | <loc> final  (per target language) |
    Decision | Notes

* `proposed` is what the terminologist suggested — read-only reference.
* `final` is what the glossary holds now; reviewers edit it.
* Decision: Approve (lock — a human signed off), Remove (drop the term),
  blank (keep the final text, unlocked).
* New terms: add a row at the bottom.

The workbook is a VIEW of the staged glossary, regenerated after every
import, so downloading and re-uploading it unchanged is a no-op.

Import is all-or-nothing: every problem is collected with its row number
and nothing is written unless the whole file is valid.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .schemas import GlossaryDelta

REVIEW_FILE = "glossary_review.xlsx"
LOCKED_FILE = "glossary.v1.xlsx"
SHEET = "Glossary 术语表"
GUIDE_SHEET = "How to fill 说明"

BASE_HEADERS = ["Source term", "Type", "Frequency", "Context", "Conflict"]
TAIL_HEADERS = ["Decision", "Notes"]
#: "Yes" = the rendering must keep its exact capitalization (`case:
#: exact`); blank = the translator capitalizes it as the style guide says
#: (#166). Optional on upload: workbooks downloaded before it existed
#: still import, and leave each term's capitalization as it was.
CASE_HEADER = "Force capitalization"
#: Where a term's translation came from before this job (#175): a client
#: glossary file, or the glossary approved in an earlier job. Read only,
#: and optional on upload.
EARLIER_HEADER = "Earlier"
_YES = {"yes", "y", "true", "1", "x", "exact", "是", "强制", "はい", "예"}
_NO = {"", "no", "n", "false", "0", "否"}

APPROVE, REMOVE = "approve", "remove"
_DECISIONS = {"approve": APPROVE, "批准": APPROVE, "remove": REMOVE,
              "删除": REMOVE, "": ""}


def proposed_header(locale: str) -> str:
    return f"{locale} proposed"


def final_header(locale: str) -> str:
    return f"{locale} final"


def review_headers(locales: List[str]) -> List[str]:
    per_locale = []
    for locale in locales:
        per_locale += [proposed_header(locale), final_header(locale)]
    return (BASE_HEADERS + [EARLIER_HEADER] + per_locale + TAIL_HEADERS
            + [CASE_HEADER])


# ------------------------------------------------------------------ rows

@dataclass
class Row:
    term: str
    type: str = "other"
    frequency: Optional[int] = None
    context: str = ""
    conflict: str = ""
    proposed: Dict[str, str] = field(default_factory=dict)
    final: Dict[str, str] = field(default_factory=dict)
    decision: str = ""
    notes: str = ""
    #: "exact" | "" — None when the uploaded table has no such column
    case: Optional[str] = ""
    #: e.g. "Locked earlier — client glossary terms.xlsx" (#175)
    earlier: str = ""


#: How each extraction conflict reads in the review (#143).
CONFLICT_LABELS = {
    "variant_cluster": "Spelled more than one way",
    "compound_mismatch": "Its part is rendered differently",
    "decided_inside": "Contains a decided term rendered differently",
    "series_mismatch": "A shared part is rendered differently",
    "polysemy": "More than one meaning",
    "collision": "Shares a rendering",
}


def build_review_rows(delta: GlossaryDelta,
                      staged: Dict[str, Dict[str, dict]],
                      locales: List[str]) -> List[Row]:
    """One row per source term from the extraction, the conflicts, and the
    current staged glossaries. Conflicted terms first, then by frequency."""
    rows: Dict[str, Row] = {}

    def row_for(term: str) -> Row:
        key = term.lower()
        if key not in rows:
            rows[key] = Row(term=term)
        return rows[key]

    for proposal in delta.new_terms:
        row = row_for(proposal.term)
        row.type = proposal.type or row.type
        row.frequency = proposal.frequency
        row.context = proposal.context_sample or ""
        row.proposed = {loc: proposal.proposed.get(loc, "") for loc in locales}
    for conflict in delta.conflicts:
        row = row_for(conflict.term)
        variants = " / ".join(conflict.variants)
        label = CONFLICT_LABELS.get(conflict.issue, conflict.issue)
        text = f"{label}: {variants}. {conflict.recommendation}".strip()
        row.conflict = f"{row.conflict}\n{text}".strip() if row.conflict else text

    in_any_locale = set()
    for locale in locales:
        for term, entry in (staged.get(locale) or {}).items():
            row = row_for(term)
            in_any_locale.add(term.lower())
            row.final[locale] = entry.get("translation") or ""
            row.type = entry.get("type") or row.type
            row.context = row.context or entry.get("context_sample") or ""
            if entry.get("locked"):
                row.decision = APPROVE
            if entry.get("case") == "exact":
                row.case = "exact"
            row.notes = entry.get("notes") or row.notes
            row.earlier = row.earlier or _earlier(entry)

    # A proposed term absent from every staged glossary was removed by an
    # earlier import; say so, so re-uploading the file does not resurrect
    # it or fail on its empty finals.
    for key, row in rows.items():
        if key not in in_any_locale and any(row.proposed.values()):
            row.decision = REMOVE

    ordered = sorted(rows.values(),
                     key=lambda r: (not r.conflict, -(r.frequency or 0),
                                    r.term.lower()))
    return group_similar(ordered)


def _earlier(entry: dict) -> str:
    """A client glossary file's or an earlier job's term, labelled; a term
    locked by this review's own Approve is not "earlier" (the Decision
    column says so)."""
    from .pe.source import PRIOR_LABELS, term_prior
    prior, detail = term_prior(entry, "staged")
    if prior not in ("locked", "tm", "memory"):
        return ""
    return f"{PRIOR_LABELS[prior]} — {detail}" if detail else PRIOR_LABELS[prior]


def _stems(term: str) -> set:
    """What a term is indexed by when looking for related terms: its
    Latin words without a plural ending, and its CJK characters."""
    out = set()
    for word in re.findall(r"[0-9A-Za-z]+", term.lower()):
        out.add(word[:-1] if len(word) > 3 and word.endswith("s")
                and not word.endswith("ss") else word)
    out.update(ch for ch in term if "\u3040" <= ch <= "\u9fff"
               or "\uac00" <= ch <= "\ud7af")
    return out


def _contains(longer: str, shorter: str) -> bool:
    from .gate_checks import _inflected_spans, term_spans
    return bool(term_spans(shorter, longer) or _inflected_spans(shorter, longer))


def group_similar(rows: List[Row]) -> List[Row]:
    """Related terms side by side (#167), so they are decided together and
    alike: "Mana", "Mana Potion" and "Large Mana Potions"; "Dragon" and
    "Dragon Slayer"; 合成 and 合成台. Two terms are related when one
    contains the other (plural or singular). A group is pulled up to where
    its first member sits in `rows`; members keep their relative order.
    Nothing else changes, so conflicts still come first."""
    by_stem: Dict[str, List[int]] = {}
    stems = [_stems(r.term) for r in rows]
    for i, found in enumerate(stems):
        for stem in found:
            by_stem.setdefault(stem, []).append(i)
    parent = list(range(len(rows)))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, row in enumerate(rows):
        candidates = set()
        for stem in stems[i]:
            bucket = by_stem[stem]
            if len(bucket) <= 200:          # a stem in everything says nothing
                candidates.update(j for j in bucket if j > i)
        for j in candidates:
            a, b = row.term, rows[j].term
            if root(i) != root(j) and (
                    (len(a) >= len(b) and _contains(a, b))
                    or (len(b) > len(a) and _contains(b, a))):
                parent[root(j)] = root(i)
    groups: Dict[int, List[int]] = {}
    for i in range(len(rows)):
        groups.setdefault(root(i), []).append(i)
    out: List[Row] = []
    placed = set()
    for i in range(len(rows)):
        if i in placed:
            continue
        for j in groups[root(i)]:
            out.append(rows[j])
            placed.add(j)
    return out


# ----------------------------------------------------------------- write

def write_review_xlsx(path: Path, rows: List[Row], locales: List[str], *,
                      game: str = "") -> Path:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = SHEET
    headers = review_headers(locales)
    sheet.append(headers)
    header_fill = PatternFill("solid", start_color="333F50")
    editable_fill = PatternFill("solid", start_color="FFF8DC")
    conflict_fill = PatternFill("solid", start_color="FDE2E1")
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
        cell.alignment = Alignment(vertical="center", wrap_text=True)

    editable = ({final_header(loc) for loc in locales} | set(TAIL_HEADERS)
                | {CASE_HEADER})
    decision_label = {APPROVE: "Approve", REMOVE: "Remove", "": ""}
    for row in rows:
        values = [row.term, row.type, row.frequency, row.context, row.conflict,
                  row.earlier]
        for loc in locales:
            values += [row.proposed.get(loc, ""), row.final.get(loc, "")]
        values += [decision_label[row.decision], row.notes,
                   "Yes" if row.case == "exact" else ""]
        sheet.append(values)
        line = sheet.max_row
        for col, header in enumerate(headers, start=1):
            cell = sheet.cell(row=line, column=col)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if header in editable:
                cell.fill = editable_fill
            elif header == "Conflict" and row.conflict:
                cell.fill = conflict_fill

    decision_col = openpyxl.utils.get_column_letter(headers.index("Decision") + 1)
    rule = DataValidation(type="list", formula1='"Approve,Remove"',
                          allow_blank=True)
    rule.add(f"{decision_col}2:{decision_col}{max(sheet.max_row, 2) + 500}")
    sheet.add_data_validation(rule)
    case_col = openpyxl.utils.get_column_letter(headers.index(CASE_HEADER) + 1)
    yes = DataValidation(type="list", formula1='"Yes"', allow_blank=True)
    yes.add(f"{case_col}2:{case_col}{max(sheet.max_row, 2) + 500}")
    sheet.add_data_validation(yes)

    widths = {"Source term": 22, "Type": 10, "Frequency": 10, "Context": 36,
              "Earlier": 28,
              "Conflict": 40, "Decision": 11, "Notes": 30, CASE_HEADER: 14}
    for col, header in enumerate(headers, start=1):
        letter = openpyxl.utils.get_column_letter(col)
        sheet.column_dimensions[letter].width = widths.get(header, 18)
    sheet.freeze_panes = "B2"

    guide = book.create_sheet(GUIDE_SHEET)
    for line in _guide_lines(game, locales):
        guide.append([line])
    guide.column_dimensions["A"].width = 110

    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)
    return path


def _guide_lines(game: str, locales: List[str]) -> List[str]:
    return [
        f"Glossary review — {game}".strip(" —"),
        "",
        "1. Edit the yellow columns only: '<language> final', Decision, Notes.",
        "   只修改黄色列：「<语言> final」、Decision、Notes。",
        "2. Decision: Approve = lock this term (signed off) · Remove = drop "
        "it · blank = keep the final text, not locked.",
        "   Decision：Approve = 锁定该术语 · Remove = 删除 · 留空 = 保留 final "
        "译文但不锁定。",
        "3. To add a term, add a row at the bottom: Source term, Type, and a "
        "final translation for EVERY language.",
        "   新增术语：在末尾加一行，填写 Source term、Type，以及每种语言的 final 译文。",
        "4. Force capitalization: Yes = the translation must keep exactly the "
        "capitalization written in 'final' (names, titles). Blank = the "
        "translator capitalizes it as the style guide says for each sentence.",
        "   Force capitalization：Yes = 译文必须严格保留 final 中的大小写（专有名词、"
        "标题）。留空 = 译者按风格指南根据句子决定大小写。",
        "5. Rows with a Conflict note come first — resolve them by editing "
        "the final text or removing a variant. Related terms (one inside "
        "another, e.g. Mana / Mana Potion) sit together: decide them alike.",
        "   带 Conflict 的行排在最前，请通过修改 final 或删除变体来解决。相关术语"
        "（一个包含另一个，如 法力 / 法力药水）排在一起，请保持译法一致。",
        "6. Do not rename, reorder or delete columns. Upload the file on the "
        "job page (G1). Any error rejects the whole file and lists the rows.",
        "   请勿修改列名或删除列。在任务页面（G1）上传。任何错误都会整体拒绝并列出行号。",
        "",
        f"Languages in this file: {', '.join(locales)}",
    ]


def write_locked_xlsx(path: Path, frozen: Dict[str, Dict[str, dict]],
                      locales: List[str], *, game: str = "") -> Path:
    """The glossary as locked at G1, every language side by side. Read
    only — the frozen JSON remains what the pipeline uses."""
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    rows: Dict[str, dict] = {}
    for locale in locales:
        for term, entry in (frozen.get(locale) or {}).items():
            row = rows.setdefault(term.lower(), {
                "term": term, "type": entry.get("type") or "other",
                "locked": False, "notes": "", "context": "",
                "exact": False, "translations": {}})
            row["translations"][locale] = entry.get("translation") or ""
            row["locked"] = row["locked"] or bool(entry.get("locked"))
            row["exact"] = row["exact"] or entry.get("case") == "exact"
            row["notes"] = row["notes"] or entry.get("notes") or ""
            row["context"] = row["context"] or entry.get("context_sample") or ""

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = SHEET
    headers = (["Source term", "Type"] + list(locales)
               + ["Locked", CASE_HEADER, "Notes", "Context"])
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", start_color="333F50")
    for row in sorted(rows.values(), key=lambda r: r["term"].lower()):
        sheet.append([row["term"], row["type"]]
                     + [row["translations"].get(loc, "") for loc in locales]
                     + ["Yes" if row["locked"] else "",
                        "Yes" if row["exact"] else "", row["notes"],
                        row["context"]])
        for cell in sheet[sheet.max_row]:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    for col, header in enumerate(headers, start=1):
        sheet.column_dimensions[openpyxl.utils.get_column_letter(col)].width = (
            36 if header in ("Context", "Notes") else 20)
    sheet.freeze_panes = "B2"
    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)
    return path


# ---------------------------------------------------------------- import

class ReviewError(ValueError):
    """The uploaded workbook cannot be applied. `problems` are
    human-readable, each naming the row when there is one."""

    def __init__(self, problems: List[str]):
        super().__init__(f"{len(problems)} problem(s) in the review table")
        self.problems = problems


@dataclass
class ImportSummary:
    changed: int = 0
    removed: int = 0
    added: int = 0
    approved: int = 0
    unchanged: int = 0
    details: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"changed": self.changed, "removed": self.removed,
                "added": self.added, "approved": self.approved,
                "unchanged": self.unchanged, "details": self.details[:200]}


def parse_review_xlsx(path: Path, locales: List[str]) -> List[Row]:
    """Read and validate an uploaded review workbook. Raises ReviewError
    listing every problem found; never returns a partial result."""
    import openpyxl
    try:
        book = openpyxl.load_workbook(path, data_only=True, read_only=True)
    except Exception as err:                       # noqa: BLE001
        raise ReviewError([f"not a readable .xlsx file ({err})"])
    if SHEET not in book.sheetnames:
        raise ReviewError([f"sheet {SHEET!r} is missing — upload the file "
                           f"downloaded from this job"])
    values = list(book[SHEET].iter_rows(values_only=True))
    if not values:
        raise ReviewError(["the glossary sheet is empty"])

    header = [str(h).strip() if h is not None else "" for h in values[0]]
    problems: List[str] = []
    expected = review_headers(locales)
    missing = [h for h in expected if h not in header
               and h not in (CASE_HEADER, EARLIER_HEADER)]
    if missing:
        problems.append(f"missing column(s): {', '.join(missing)}")
    known_locale_cols = {h for h in expected}
    stray = [h for h in header if h and h not in known_locale_cols
             and (h.endswith(" final") or h.endswith(" proposed"))]
    if stray:
        problems.append(f"language column(s) not on this job: "
                        f"{', '.join(stray)} (job languages: "
                        f"{', '.join(locales)})")
    if problems:
        raise ReviewError(problems)
    col = {h: header.index(h) for h in expected if h in header}

    def cell(raw: tuple, name: str) -> str:
        i = col[name]
        value = raw[i] if i < len(raw) else None
        return "" if value is None else str(value).strip()

    rows: List[Row] = []
    seen: Dict[str, int] = {}
    for number, raw in enumerate(values[1:], start=2):
        if raw is None or all(v is None or str(v).strip() == "" for v in raw):
            continue
        term = cell(raw, "Source term")
        decision_raw = cell(raw, "Decision")
        decision = _DECISIONS.get(decision_raw.lower())
        finals = {loc: cell(raw, final_header(loc)) for loc in locales}
        proposed = {loc: cell(raw, proposed_header(loc)) for loc in locales}
        if not term:
            problems.append(f"row {number}: Source term is empty")
            continue
        if term.lower() in seen:
            problems.append(f"row {number}: {term!r} duplicates row "
                            f"{seen[term.lower()]}")
            continue
        seen[term.lower()] = number
        if decision is None:
            problems.append(f"row {number} ({term}): Decision "
                            f"{decision_raw!r} is not Approve, Remove or blank")
            continue
        if decision != REMOVE:
            filled = [loc for loc in locales if finals[loc]]
            had_proposal = any(proposed.values())
            if not filled and had_proposal:
                problems.append(f"row {number} ({term}): every final is empty "
                                f"— use Decision = Remove to drop a term")
                continue
            empty = [loc for loc in locales if not finals[loc]]
            if filled and empty:
                problems.append(f"row {number} ({term}): no final for "
                                f"{', '.join(empty)} — fill every language "
                                f"or use Remove")
                continue
        case: Optional[str] = None
        if CASE_HEADER in col:
            raw_case = cell(raw, CASE_HEADER)
            if raw_case.lower() in _YES:
                case = "exact"
            elif raw_case.lower() in _NO:
                case = ""
            else:
                problems.append(f"row {number} ({term}): {CASE_HEADER} "
                                f"{raw_case!r} is not Yes or blank")
                continue
        rows.append(Row(term=term, type=cell(raw, "Type"),
                        context=cell(raw, "Context"),
                        proposed=proposed, final=finals, decision=decision,
                        notes=cell(raw, "Notes"), case=case))
    if problems:
        raise ReviewError(problems)
    return rows


def apply_review(rows: List[Row], staged: Dict[str, Dict[str, dict]],
                 locales: List[str]
                 ) -> Tuple[Dict[str, Dict[str, dict]], ImportSummary]:
    """The new staged glossary per locale, and what changed. Keys of an
    existing entry the table does not show (forms, sense notes, …) are
    kept. A row with every final empty and no proposal — a conflict note
    for a term that was never proposed — adds nothing."""
    summary = ImportSummary()
    existing = {loc: {t.lower(): (t, e) for t, e in (staged.get(loc) or {}).items()}
                for loc in locales}
    out: Dict[str, Dict[str, dict]] = {loc: {} for loc in locales}
    listed = set()

    for row in rows:
        key = row.term.lower()
        listed.add(key)
        was_present = any(key in existing[loc] for loc in locales)
        if row.decision == REMOVE:
            if was_present:
                summary.removed += 1
                summary.details.append(f"removed {row.term}")
            continue
        if not any(row.final.values()):
            continue                                  # conflict-only note
        changed = False
        for loc in locales:
            name, old = existing[loc].get(key, (row.term, None))
            entry = dict(old or {})
            entry["translation"] = row.final[loc]
            entry["type"] = row.type or entry.get("type") or "other"
            entry["context_sample"] = (entry.get("context_sample")
                                       or row.context or None)
            entry["locked"] = row.decision == APPROVE
            if row.notes:
                entry["notes"] = row.notes
            else:
                entry.pop("notes", None)
            if row.case == "exact":
                entry["case"] = "exact"
            elif row.case == "" and entry.get("case") == "exact":
                entry.pop("case")             # back to the style guide
            if old is not None and _view(old) != _view(entry):
                changed = True
            out[loc][name] = entry
        if not was_present:
            summary.added += 1
            summary.details.append(f"added {row.term}")
        elif changed:
            summary.changed += 1
            summary.details.append(f"changed {row.term}")
        else:
            summary.unchanged += 1
        if row.decision == APPROVE:
            summary.approved += 1

    # A term in the glossary but missing from the uploaded table was not
    # reviewed; keep it rather than treat a deleted row as a removal.
    for loc in locales:
        for key, (name, entry) in existing[loc].items():
            if key not in listed:
                out[loc][name] = entry
    return out, summary


def _view(entry: dict) -> tuple:
    """What the table can change about an entry."""
    return ((entry.get("translation") or ""), entry.get("type") or "other",
            bool(entry.get("locked")), entry.get("notes") or "",
            entry.get("case") or "context")


def load_staged(stage_dir: Path, locales: List[str]) -> Dict[str, Dict[str, dict]]:
    out = {}
    for loc in locales:
        path = stage_dir / f"t1.{loc}.staged.json"
        out[loc] = (json.loads(path.read_text(encoding="utf-8")).get("terms", {})
                    if path.exists() else {})
    return out


def load_frozen(stage_dir: Path, locales: List[str]) -> Dict[str, Dict[str, dict]]:
    """The NEWEST frozen glossary per locale (v1 from G1, later versions
    from approved post-editing glossary sessions)."""
    from .glossary_versions import load_latest
    return {loc: load_latest(stage_dir, loc)[1] for loc in locales}
