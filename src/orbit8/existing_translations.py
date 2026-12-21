"""Translations a source file already holds, and what the job does with them (#64).

A translated `.po` (every msgstr filled) used to be read for its msgids
only: the translations were ignored, nothing said they were there, and a
delivery would have replaced them. The Sources page now reports them, and
the operator chooses:

- **review**: they become that language's translations before the
  translation step (status accepted, resolution "existing"). The AI
  translates only the entries left empty or marked fuzzy, and LQA checks
  everything, so the result is a review of the client's translations;
- **ignore**: every string is translated fresh (the default, and the
  behaviour before this), for example to compare with them.

The choice can change until translation into that language starts.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Optional

USES = ("review", "ignore")
RESOLUTION = "existing"


def _language_of(text: str) -> Optional[str]:
    """The `Language:` header of a PO file, as a standard code."""
    from .intake_wizard import normalize_locale
    found = re.search(r'^"Language:\s*([A-Za-z_@-]+)', text, re.M)
    if not found:
        return None
    code = found.group(1).split("@")[0].replace("_", "-")
    parts = code.split("-")
    if len(parts) == 2 and len(parts[1]) == 2:
        code = f"{parts[0].lower()}-{parts[1].upper()}"
    return normalize_locale(code)


def detect(path: Path) -> Optional[dict]:
    """{locale, count, of, fuzzy} when the file carries translations."""
    path = Path(path)
    if path.suffix.lower() not in (".po",):
        return None
    from .po_file import read_po
    try:
        entries = read_po(path)
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except (OSError, ValueError):
        return None
    filled = [e for e in entries if e.target.strip()]
    if not filled:
        return None
    return {"locale": _language_of(text),
            "count": sum(1 for e in filled if not e.fuzzy),
            "fuzzy": sum(1 for e in filled if e.fuzzy),
            "of": len(entries)}


def choice(job) -> Optional[dict]:
    return job.control.get("existing_translations")


def _started(job, locale: str) -> bool:
    path = job.store.run_db_path(locale)
    if not path.exists():
        return False
    return any(r["status"] != "pending" for r in job._run_db(locale).all_segments())


def validate(job, use: str, locale: Optional[str]) -> str:
    """The locale the choice applies to; ValueError when it cannot."""
    if use not in USES:
        raise ValueError(f"use is one of {', '.join(USES)}")
    targets = job._intake().target_locales
    found = [d for d in (detect(Path(p)) for p in job.control.get("source_files", []))
             if d]
    if not found:
        raise ValueError("the source files hold no translations")
    locale = locale or next((d["locale"] for d in found if d["locale"]), None)
    if locale is None and len(targets) == 1:
        locale = targets[0]
    if use == "ignore":
        # Ignoring needs no target: nothing is imported anywhere.
        if locale in targets and _started(job, locale):
            raise ValueError(f"translation into {locale} has started; the "
                             f"choice can no longer change")
        return locale or ""
    if not locale:
        raise ValueError("which language are the translations in?")
    if locale not in targets:
        raise ValueError(f"{locale} is not a target language of this job "
                         f"({', '.join(targets)}); add it first")
    if _started(job, locale):
        raise ValueError(f"translation into {locale} has started; the choice "
                         f"can no longer change")
    return locale


def save(job, use: str, locale: Optional[str], *, by: Optional[str]) -> dict:
    locale = validate(job, use, locale)
    record = {"use": use, "locale": locale, "by": by}
    control = job.control
    control["existing_translations"] = record
    job.store.save_control(control)
    return record


def by_key(job) -> Dict[str, str]:
    """key -> translation (non-empty, not fuzzy) over every source file.
    A key that two files share for different text is namespaced
    `<file>::<key>` at ingest, so both spellings are listed."""
    from .po_file import read_po
    received = job.store.job_dir / "10-received"
    out: Dict[str, str] = {}
    for raw in job.control.get("source_files", []):
        path = Path(raw)
        if path.suffix.lower() != ".po" or not path.exists():
            continue
        try:
            name = path.relative_to(received).as_posix()
        except ValueError:
            name = path.name
        for e in read_po(path):
            if e.target.strip() and not e.fuzzy:
                out.setdefault(e.key, e.target)
                out.setdefault(f"{name}::{e.key}", e.target)
    return out


def import_into(job, locale: str) -> int:
    """Before translating `locale`: when the operator chose "review" for
    it, every still-pending string with an existing translation takes it.
    Returns how many. Safe to call again."""
    chosen = choice(job)
    if not chosen or chosen.get("use") != "review" or chosen.get("locale") != locale:
        return 0
    targets = by_key(job)
    run_db = job._run_db(locale)
    done = 0
    for row in run_db.by_status("pending"):
        target = next((targets[k] for k in row["keys"] if k in targets), None)
        if target is not None:
            run_db.record(row["uid"], status="accepted", target=target,
                          resolution=RESOLUTION)
            done += 1
    return done


def summary(job) -> List[dict]:
    """Per source file with translations, for the Sources page and chat."""
    out = []
    for raw in job.control.get("source_files", []):
        found = detect(Path(raw))
        if found:
            out.append({"file": Path(raw).name, **found})
    return out
