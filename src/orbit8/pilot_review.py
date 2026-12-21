"""What a reviewer looks at for G2: the pilot's strings, side by side.

The pilot used to leave only `run_summary.pilot.<locale>`, counts for the
whole job, so G2 ("the pilot is representative") was approved without
seeing a translation. This reads the strings the pilot translated back out
of each language's run database: source, translation, what happened to
each, the checker's notes and the glossary terms it was held to. The same
rows go to the page and to a workbook with columns for the reviewer.

Read on demand, so it shows what the strings are now (a later edit
shows) and works for a pilot run before its sample was recorded.
"""
from __future__ import annotations

import io
import logging
from pathlib import Path
from typing import Dict, List, Optional

from .schemas import MTPEReason, TranslateRunSummary

log = logging.getLogger(__name__)

PILOT_FILE = "pilot_review.xlsx"

#: How a pilot string ended up, in words.
OUTCOMES = {
    "translated": "Accepted",
    "prefill": "From the glossary",
    "reuse": "From translation memory",
    MTPEReason.DOMAIN_POLICY.value: "To post-editing: story or store text "
                                    "always gets a person",
    MTPEReason.FAILURE.value: "To post-editing: checks still failed after "
                              "repairs",
    MTPEReason.LOW_CONFIDENCE.value: "To post-editing: string type uncertain",
}
#: What a pilot can have produced. A pilot run before its sample was
#: recorded is found by these: strings the client's files or TM filled
#: are not the pilot's.
_PILOT_RESOLUTIONS = frozenset(OUTCOMES)

#: String types as the console names them.
TYPE_LABELS = {"dialogue": "Dialogue", "ui": "UI",
               "map": "Map / place names", "item_desc": "Item / skill text",
               "system": "System messages", "marketing": "Marketing"}

REVIEW_HEADERS = ("Verdict", "Correction", "Comment")
HEADERS = ("Key", "Type", "Source", "Translation", "Outcome",
           "Checker notes", "Glossary terms") + REVIEW_HEADERS
VERDICTS = ("OK", "Fix")


def _summary(job, locale: str) -> Optional[TranslateRunSummary]:
    if not job.store.exists(4, f"run_summary.pilot.{locale}"):
        return None
    return job.store.read(4, f"run_summary.pilot.{locale}",
                          TranslateRunSummary)


def _outcome(row: dict) -> str:
    if row["status"] == "pending":
        return "Not translated yet"
    if row["status"] == "flagged":
        return "Flagged for review"
    return OUTCOMES.get(row["resolution"] or "", "Accepted")


def _uids(job, locale: str, summary: TranslateRunSummary, run_db) -> List[str]:
    if summary.sample:
        return list(summary.sample)
    # A pilot run before its sample was recorded: only while production
    # has not run is
    # "what the AI translated" the same as "what the pilot translated".
    if job.store.exists(4, f"run_summary.production.{locale}"):
        return []
    return [row["uid"] for row in run_db.all_segments()
            if row["status"] != "pending"
            and row["resolution"] in _PILOT_RESOLUTIONS]


def locale_review(job, locale: str) -> Optional[dict]:
    """One language's pilot: its strings and counts. None before the
    pilot has run for it."""
    summary = _summary(job, locale)
    if summary is None:
        return None
    run_db = job._run_db(locale)
    try:
        glossary = job._glossary(locale)
    except Exception:                                  # noqa: BLE001
        glossary = None
    rows = []
    for uid in _uids(job, locale, summary, run_db):
        row = run_db.get(uid)
        if row is None:                 # retired by a newer source version
            continue
        terms = []
        if glossary is not None:
            terms = [f"{t.term} → {t.translation}"
                     for t in glossary.brief_for([row["text"]]).terms]
        rows.append({
            "uid": uid,
            "key": (row["keys"] or [""])[0],
            "type": row["domain"],
            "source": row["text"],
            "translation": row["target"] or "",
            "status": row["status"],
            "outcome": _outcome(row),
            "notes": [f.message for f in row["findings"]],
            "terms": terms,
        })
    ai = [r for r in rows if r["outcome"] not in
          (OUTCOMES["prefill"], OUTCOMES["reuse"])]
    pending = run_db.counts().get("pending", 0)
    per_string = summary.tokens_spent / len(ai) if ai else 0.0
    return {
        "locale": locale,
        "sample_recorded": bool(summary.sample),
        "strings": len(rows),
        "accepted": sum(r["status"] == "accepted" for r in rows),
        "post_editing": sum(r["status"] in ("mtpe", "flagged") for r in rows),
        "with_notes": sum(bool(r["notes"]) for r in rows),
        "types": _type_counts(rows),
        "tokens": summary.tokens_spent,
        "tokens_per_string": per_string,
        "remaining": pending,
        # The pilot reviews every string and samples twice, production
        # does neither, so this is a ceiling, not a quote.
        "remaining_tokens_at_most": per_string * pending,
        "rows": rows,
    }


def _type_counts(rows: List[dict]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for row in rows:
        out[row["type"]] = out.get(row["type"], 0) + 1
    return out


def review(job) -> dict:
    """Every target language's pilot, in the job's order."""
    locales = job._intake().target_locales
    found = [locale_review(job, locale) for locale in locales]
    return {"locales": [f for f in found if f is not None],
            "waiting": [loc for loc, f in zip(locales, found) if f is None]}


# ----------------------------------------------------------------- workbook

def _guide(game: str) -> List[str]:
    return [
        f"Pilot review — {game}" if game else "Pilot review",
        "",
        "Each language's sheet lists the strings the pilot translated, "
        "with what happened to each and the checker's notes.",
        "Fill the yellow columns: Verdict (OK or Fix), Correction (your "
        "version of the translation) and Comment (why, or a note on style).",
        "Outcome: 'Accepted' strings passed the checks; 'To post-editing' "
        "ones go to a person in the full run as well.",
        "Glossary terms: the locked terms in that string and how they must "
        "be translated.",
        "Send the filled workbook back to the project manager, who approves "
        "G2 or sends the pilot back before the full translation runs.",
    ]


def workbook(job) -> bytes:
    """The pilot review workbook: a summary sheet, then one sheet per
    language with the reviewer's columns in yellow."""
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    data = review(job)
    game = job._intake().game
    header_fill = PatternFill("solid", start_color="333F50")
    editable_fill = PatternFill("solid", start_color="FFF8DC")
    note_fill = PatternFill("solid", start_color="FDE2E1")

    def head(sheet) -> None:
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = header_fill
            cell.alignment = Alignment(vertical="center", wrap_text=True)

    book = openpyxl.Workbook()
    summary = book.active
    summary.title = "Summary"
    summary.append(["Language", "Strings", "Accepted", "To post-editing",
                    "With checker notes", "Types", "Tokens used",
                    "Still to translate", "Full run, at most (tokens)"])
    head(summary)
    for loc in data["locales"]:
        summary.append([
            loc["locale"], loc["strings"], loc["accepted"],
            loc["post_editing"], loc["with_notes"],
            ", ".join(f"{TYPE_LABELS.get(t, t)} {n}" for t, n in
                      sorted(loc["types"].items(), key=lambda kv: -kv[1])),
            round(loc["tokens"]), loc["remaining"],
            # no tokens (a dry run, or all from the glossary): no estimate
            round(loc["remaining_tokens_at_most"]) if loc["tokens"] else ""])
    for col, width in zip("ABCDEFGHI", (10, 9, 10, 14, 16, 36, 12, 16, 22)):
        summary.column_dimensions[col].width = width
    summary.append([])
    for line in _guide(game):
        summary.append([line])

    widths = {"Key": 22, "Type": 11, "Source": 44, "Translation": 44,
              "Outcome": 24, "Checker notes": 40, "Glossary terms": 28,
              "Verdict": 9, "Correction": 44, "Comment": 30}
    for loc in data["locales"]:
        sheet = book.create_sheet(f"Pilot {loc['locale']}"[:31])
        sheet.append(list(HEADERS))
        head(sheet)
        for row in loc["rows"]:
            sheet.append([row["key"], TYPE_LABELS.get(row["type"], row["type"]),
                          row["source"],
                          row["translation"], row["outcome"],
                          "\n".join(row["notes"]), "\n".join(row["terms"]),
                          "", "", ""])
            line = sheet.max_row
            for col, header in enumerate(HEADERS, start=1):
                cell = sheet.cell(row=line, column=col)
                cell.alignment = Alignment(vertical="top", wrap_text=True)
                if header in REVIEW_HEADERS:
                    cell.fill = editable_fill
                elif header == "Checker notes" and row["notes"]:
                    cell.fill = note_fill
        verdict = get_column_letter(HEADERS.index("Verdict") + 1)
        rule = DataValidation(type="list",
                              formula1='"' + ",".join(VERDICTS) + '"',
                              allow_blank=True)
        rule.add(f"{verdict}2:{verdict}{max(sheet.max_row, 2)}")
        sheet.add_data_validation(rule)
        for col, header in enumerate(HEADERS, start=1):
            sheet.column_dimensions[get_column_letter(col)].width = \
                widths[header]
        sheet.freeze_panes = "C2"
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def write(job) -> Optional[Path]:
    """Save the workbook beside the pilot's artifacts, so it is listed
    with the job's files. Best effort: a spreadsheet failure must not stop
    the pipeline."""
    try:
        path = job.store.stage_dir(4) / PILOT_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(workbook(job))
        return path
    except Exception:                                  # noqa: BLE001
        log.exception("pilot review workbook failed for %s", job.job_id)
        return None
