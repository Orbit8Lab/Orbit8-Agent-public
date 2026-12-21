"""A job's languages: standard codes, and changing them before work starts.

A job created with target "cn" (a country, not a language) matched no
language rules: no default style guide, and checks that treat Chinese
specially saw a non-Chinese target. Codes are standardized when a job is
created ("cn" -> "zh-CN", noted on the job), and a job's languages can be
changed from the web or the chat until work depends on them:

- the source language until the strings are read (ingest);
- the target languages until the glossary step starts, the first step
  that writes anything per target language.
"""
from __future__ import annotations

from typing import List, Optional, Tuple

from .intake_wizard import locale_mistake
from .safe_names import is_locale
from .schemas import IntakeBrief

#: Stages that write per-target-language work (glossary onward).
TARGET_STAGES = range(3, 8)


def standardize(code: str) -> str:
    """The standard code for a common mistake ("cn" -> "zh-CN"), else the
    code as given."""
    code = code.strip()
    return locale_mistake(code) or code


def standardize_all(source_lang: str, targets: List[str]
                    ) -> Tuple[str, List[str], List[str]]:
    """(source, targets, notes): standard codes, duplicates dropped, and a
    note for each code that changed."""
    notes: List[str] = []

    def fix(code: str) -> str:
        fixed = standardize(code)
        if fixed != code.strip():
            notes.append(f"{code!r} is not a language code; standardized "
                         f"to {fixed!r}")
        return fixed

    source = fix(source_lang)
    out: List[str] = []
    for code in targets:
        fixed = fix(code)
        if fixed not in out:
            out.append(fixed)
    return source, out, notes


def problems(source_lang: str, targets: List[str]) -> List[str]:
    """Why a set of languages cannot be used (empty when fine)."""
    found = [f"not a locale code: {c!r} (use codes like en, zh-CN, pt-BR)"
             for c in [source_lang, *targets] if not is_locale(c)]
    if not targets:
        found.append("name at least one target language")
    if source_lang in targets:
        found.append(f"{source_lang!r} is both the source and a target")
    return found


def _ingested(job) -> bool:
    return job.store.exists(1, "strings")


def _target_work_started(job) -> bool:
    return any((job.store.job_dir / f"s{n}").exists() for n in TARGET_STAGES)


def _translated(job, locale: str) -> int:
    path = job.store.run_db_path(locale)
    if not path.exists():
        return 0
    return sum(1 for r in job._run_db(locale).all_segments()
               if (r.get("target") or "").strip())


def plan(job, args: dict) -> Tuple[IntakeBrief, List[str]]:
    """The intake with the requested languages, and what changes. Without
    `source_lang` / `target_locales` it standardizes the current ones.
    Raises ValueError with the reason a change is refused."""
    intake = job._intake()
    source = args.get("source_lang") or intake.source_lang
    targets = args.get("target_locales") or list(intake.target_locales)
    if isinstance(targets, str):
        targets = [t.strip() for t in targets.split(",") if t.strip()]
    source, targets, _notes = standardize_all(source, targets)
    found = problems(source, targets)
    if found:
        raise ValueError("; ".join(found))
    changes: List[str] = []
    if source != intake.source_lang:
        if _ingested(job):
            raise ValueError("the strings were already read in "
                             f"{intake.source_lang}; the source language can "
                             "only change before ingest")
        changes.append(f"source {intake.source_lang} -> {source}")
    if targets != list(intake.target_locales):
        if _target_work_started(job):
            raise ValueError("work per target language has started (glossary "
                             "onward); target languages can no longer change")
        removed = [t for t in intake.target_locales if t not in targets]
        busy = [t for t in removed if _translated(job, t)]
        if busy:
            raise ValueError(f"{', '.join(busy)} already has translations")
        changes.append(f"targets {', '.join(intake.target_locales)} -> "
                       f"{', '.join(targets)}")
    return intake.model_copy(update={"source_lang": source,
                                     "target_locales": targets}), changes


def apply(job, args: dict, *, by: Optional[str]) -> dict:
    intake, changes = plan(job, args)
    if not changes:
        return {"status": "unchanged", "source_lang": intake.source_lang,
                "target_locales": intake.target_locales}
    old = job._intake()
    for locale in old.target_locales:
        if locale not in intake.target_locales:
            path = job.store.run_db_path(locale)
            if path.exists() and not _translated(job, locale):
                path.unlink()               # an empty store left by a view
    job.store.write(0, "intake", intake,
                    produced_by=f"human:{by or 'operator'}:set-languages")
    control = job.control
    control["language_changes"] = [*control.get("language_changes", []),
                                   {"by": by, "changes": changes}]
    job.store.save_control(control)
    return {"status": "done", "changes": changes,
            "source_lang": intake.source_lang,
            "target_locales": intake.target_locales}


def nonstandard(job) -> List[str]:
    """Codes on this job that are common mistakes, as notes for the chat."""
    try:
        intake = job._intake()
    except Exception:                           # noqa: BLE001
        return []
    return [f"{c!r} should be {standardize(c)!r}"
            for c in [intake.source_lang, *intake.target_locales]
            if standardize(c) != c]
