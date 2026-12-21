"""Read-file tasks for translation pairs and glossary review files (#101,
PR B of epic #99).

Two live readers still used the old one-shot script writer (`codegen`),
which saw the first 4 KB of a file and checked only the output's shape:

- bilingual files for LQA (`controller._bilingual_fallback`): a client's
  xlsx/csv of translations, either one sheet with source and target
  columns or a source export plus a per-locale export;
- glossary review files (`glossary_import`): a locked term sheet or a
  change-request table.

Both now run on the shared task loop (`task_loop.run_task`) the way source
intake does (#63): the model sees each file's structural profile, the
skill and templates; each script runs twice in the sandbox with the
vetted parsers and `orbit8_read` helpers; and only output that passes the
semantic checks below is delivered. On a retry the model is told which
check failed and on which rows.

Pair checks (a wrong pairing is the failure that matters: it looks like
a perfectly shaped file and turns every LQA finding into noise):
- keys unique and stable across two runs;
- the source is in the source language, and every source row was read;
- the target is in the target language;
- the target is not the source copied (the same column read twice);
- targets are present (a file of one language cannot be paired);
- placeholders mostly agree between source and target;
- source and target come from the same row, or from rows that carry the
  same key (catches a join that is off by one).
"""
from __future__ import annotations

import hashlib
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import intake_checks as ic
from . import source_formats as sf
from .codegen import AdapterRecord, UnsatisfiableInput, layout_fingerprint, \
    validate_pairs
from .intake_helpers import HELPERS
from .llm import Provider, model_fingerprint
from .sandbox import run_sandboxed
from . import prompts
from .task_loop import MAX_ATTEMPTS, Task, TaskFailed, run_task

#: Share of non-empty targets allowed outside the target language's
#: script (names, numbers and untranslated strings exist in real files).
TARGET_SCRIPT_TOLERANCE = 0.3
#: More empty targets than this and the files were not paired.
MAX_EMPTY = 0.5
#: More targets identical to their source than this: the same column twice.
MAX_COPIED = 0.3
#: More pairs with different placeholders than this: rows are misaligned.
MAX_TOKEN_MISMATCH = 0.5
#: Verified pairs whose source and target sit on different rows.
ALIGN_TOLERANCE = 0.02

_HELPER_LINE = prompts.text("pair_reader.helpers")

PAIR_SYSTEM = prompts.text("pair_reader.system", helpers=_HELPER_LINE)

REVIEW_SYSTEM = prompts.text("pair_reader.review_system",
                             helpers=_HELPER_LINE)


class ReadFailed(TaskFailed):
    """No script passed the checks; the message says what is still wrong."""

    def __init__(self, message: str):
        super().__init__(message, feedback=message)


def _loop(provider: Optional[Provider], task: Task,
          start_from: Optional[str]):
    """run_task, except that without a model (a dry run) only a stored
    script that still passes is used."""
    if provider is None:
        if start_from:
            output, report = task.attempt(start_from)
            if report.passed:
                from .task_loop import TaskResult
                return TaskResult(start_from, output, report, 0, "stored", [])
            raise TaskFailed("the stored script no longer passes and a dry "
                             "run cannot write a new one",
                             feedback=report.feedback())
        raise TaskFailed("a dry run cannot write a reading script; run "
                         "without --dry-run once",
                         feedback="no model in a dry run")
    return run_task(provider, task, start_from=start_from)


class _Unsatisfiable(Exception):
    """Carries UnsatisfiableInput past the loop's ValueError handling: no
    script can fix the input, so it must not be retried."""


@dataclass
class ReadResult:
    record: AdapterRecord
    output: list
    report: ic.CheckReport
    fingerprint: str
    prompts: List[str] = field(default_factory=list)


# ------------------------------------------------------------- context

def _profile(path: Path) -> str:
    try:
        return ic.profile_text(ic.profile(path))
    except Exception:
        from .codegen import _sample_of          # e.g. a .docx
        return (f"File {path.name}: no structural profile; start of its "
                f"content:\n{_sample_of(path.read_bytes())}")


def _profiles(paths: Sequence[Path]) -> str:
    return "\n\n".join(f"=== argv[{n}] — {p.name} ===\n{_profile(p)}"
                       for n, p in enumerate(paths, 1))


def _templates(ids: Sequence[str], root=None, tenant: str = "default"
               ) -> List[Tuple[str, str]]:
    from .template_library import TemplateLibrary
    lib = TemplateLibrary(Path(root or "."), tenant)
    out = []
    for tid in ids:
        try:
            out.append((tid, lib.download(tid).data.decode("utf-8")))
        except Exception:
            continue
    return out


def _prompt(head: List[str], paths: Sequence[Path],
            templates: List[Tuple[str, str]], previous: Optional[str],
            feedback: Optional[str]) -> str:
    parts = list(head)
    parts.append("STRUCTURAL PROFILE OF EACH FILE:\n" + _profiles(paths))
    for tid, code in templates:
        parts.append(f"TEMPLATE {tid}:\n{code}")
    if previous:
        parts.append("YOUR PREVIOUS SCRIPT:\n" + previous)
        parts.append("IT FAILED THESE CHECKS — fix exactly this, keep what "
                     "was right:\n" + (feedback or "unknown"))
    parts.append("Write the script now. Output ONLY the Python code.")
    return "\n\n".join(parts)


def _run(script: str, paths: Sequence[Path]) -> str:
    result = run_sandboxed(script, [Path(p) for p in paths], packages=True,
                           helpers=HELPERS)
    if not result.ok:
        raise ValueError(f"the script failed (exit {result.returncode}"
                         f"{', timeout' if result.timed_out else ''}): "
                         f"{result.stderr[-800:]}")
    return result.stdout


# ------------------------------------------------------- where texts sit

def _indexes(paths: Sequence[Path]) -> List[ic._Index]:
    """Cell indexes of the spreadsheets among `paths` (row checks only
    mean something in a sheet)."""
    out = []
    for p in paths:
        if Path(p).suffix.lower() in sf.TABULAR:
            try:
                out.append(ic._Index(Path(p)))
            except Exception:
                continue
    return out


def _holding(indexes: List[ic._Index], texts: List[str]
             ) -> Optional[ic._Index]:
    """The index holding most of `texts` (where a column was read from)."""
    best, hits = None, 0
    for index in indexes:
        n = sum(1 for t in texts if t in index.where)
        if n > hits:
            best, hits = index, n
    return best


def _rows(index: ic._Index, text: str) -> set:
    return {(sheet, row) for sheet, row, _col in index.where.get(text, [])}


# ----------------------------------------------------------- pair checks

def _check_rows_read(items, index: ic._Index, name: str) -> ic.Check:
    """Every non-empty cell below the first row read, in each column the
    reading took text from, was read (or left out by a filter column).
    Measured from the first row read, not from a detected header: a term
    sheet's header ("EN Term") sits under banner rows that no header
    vocabulary knows, and the script has already decided where data
    starts."""
    columns: Dict[Tuple[str, int], List[int]] = defaultdict(list)
    for _k, text in items:
        for sheet, row, col in index.where.get(text, []):
            columns[(sheet, col)].append(row)
    used = {c: rows for c, rows in columns.items()
            if len(rows) >= 0.1 * len(items)}
    if not used:
        return ic.Check(name, True, "texts not found verbatim in the sheet: "
                        "rows not compared")
    extracted = {t for _k, t in items}
    expected, missing_by = 0, {}
    for (sheet, col), rows in used.items():
        table, first = index.sheets[sheet], min(rows)
        kept, missing = [], []
        for r, row in enumerate(table, 1):
            if r < first or col >= len(row) or not str(row[col]).strip():
                continue
            (kept if str(row[col]) in extracted else missing).append(r)
        if missing and ic._filter_rule(table, first - 1, col, kept,
                                       missing) is not None:
            missing = []
        expected += len(kept) + len(missing)
        if missing:
            missing_by[(sheet, col)] = missing
    lost = sum(len(m) for m in missing_by.values())
    if not expected or lost / expected <= ic.COVERAGE_TOLERANCE:
        return ic.Check(name, True, f"{expected - lost} of {expected} "
                        f"non-empty cells in the column(s) read were read")
    where = "; ".join(f"rows {ic.ranges(rs)} of sheet {s!r} column "
                      f"{sf._col_letter(c)}" for (s, c), rs in missing_by.items())
    return ic.Check(name, False, f"{lost} of {expected} non-empty cells in "
                    f"the column(s) it read were left out ({where}). Read "
                    f"every row to the end of the data",
                    [f"sheet {s!r} row {r}: "
                     f"{str(index.sheets[s][r - 1][c])[:60]}"
                     for (s, c), rs in missing_by.items() for r in rs[:3]])


def _check_paired(pairs) -> ic.Check:
    empty = [k for k, _s, t, _l in pairs if not t.strip()]
    if len(empty) / len(pairs) <= MAX_EMPTY:
        return ic.Check("targets paired", True,
                        f"{len(pairs) - len(empty)} of {len(pairs)} rows have "
                        f"a target"
                        + (f"; {len(empty)} are untranslated" if empty else ""))
    return ic.Check("targets paired", False,
                    f"{len(empty)} of {len(pairs)} rows have no target. Pair "
                    f"each source row with its translation: same row in one "
                    f"file, or the same key in the target file", empty[:6])


def _check_target_script(pairs, target_lang: str) -> ic.Check:
    expected = ic._expected(target_lang)
    scored, wrong = 0, []
    for key, source, target, _l in pairs:
        if not target.strip() or target.strip() == source.strip():
            continue
        script = ic.script_of(target)
        if script is None:
            continue
        scored += 1
        if script not in expected:
            wrong.append((key, target, script))
    if not scored or len(wrong) / scored <= TARGET_SCRIPT_TOLERANCE:
        return ic.Check("target language", True,
                        f"{scored - len(wrong)} of {scored} targets are in "
                        f"the {target_lang} script")
    script = max({s for _k, _t, s in wrong},
                 key=lambda s: sum(1 for w in wrong if w[2] == s))
    return ic.Check("target language", False,
                    f"{len(wrong)} of {scored} targets are "
                    f"{ic._SCRIPT_NAMES.get(script, script)}, but the target "
                    f"language is {target_lang}. Probably the wrong column or "
                    f"file for the target",
                    [f"{k}: {t[:60]}" for k, t, _s in wrong[:6]])


def _check_not_copied(pairs) -> ic.Check:
    worded = [(k, s, t) for k, s, t, _l in pairs
              if t.strip() and ic.script_of(s) is not None]
    same = [(k, s) for k, s, t in worded if s.strip() == t.strip()]
    if not worded or len(same) / len(worded) <= MAX_COPIED:
        return ic.Check("target is not the source", True,
                        f"{len(same)} of {len(worded)} targets equal their "
                        f"source")
    return ic.Check("target is not the source", False,
                    f"{len(same)} of {len(worded)} targets are identical to "
                    f"their source: the source column was probably read "
                    f"twice", [f"{k}: {s[:60]}" for k, s in same[:6]])


def _check_placeholders(pairs) -> ic.Check:
    tokened = [(k, s, t) for k, s, t, _l in pairs
               if t.strip() and ic._tokens(s)]
    off = [(k, s, t) for k, s, t in tokened
           if sorted(ic._tokens(s)) != sorted(ic._tokens(t))]
    if not tokened or len(off) / len(tokened) <= MAX_TOKEN_MISMATCH:
        return ic.Check("placeholders agree", True,
                        f"{len(tokened) - len(off)} of {len(tokened)} pairs "
                        f"with placeholders keep them"
                        + (f"; {len(off)} differ (LQA will flag them)"
                           if off else ""))
    return ic.Check("placeholders agree", False,
                    f"{len(off)} of {len(tokened)} pairs have different "
                    f"placeholders in source and target: rows are probably "
                    f"misaligned", [f"{k}: {s[:40]!r} → {t[:40]!r}"
                                    for k, s, t in off[:6]])


def _check_aligned(pairs, indexes: List[ic._Index]) -> ic.Check:
    """Source and target on the same row of one sheet, or each on a row
    that carries the pair's key. Pairs that can't be placed (derived keys
    across two files, text not verbatim) are not judged here."""
    if not indexes:
        return ic.Check("source and target on the same row", True,
                        "no spreadsheet: rows not compared")
    verified, wrong = 0, []
    for key, source, target, _l in pairs:
        if not target.strip():
            continue
        decided = None
        for index in indexes:
            sr, tr = _rows(index, source), _rows(index, target)
            if sr and tr:
                decided = bool(sr & tr)
                if decided:
                    break
        if decided is None:
            src = [(i, _rows(i, source) & _rows(i, key)) for i in indexes
                   if _rows(i, source) and _rows(i, key)]
            tgt = [(i, _rows(i, target) & _rows(i, key)) for i in indexes
                   if _rows(i, target) and _rows(i, key)]
            if src and tgt:
                decided = any(r for _i, r in src) and any(r for _i, r in tgt)
        if decided is None:
            continue
        verified += 1
        if not decided:
            wrong.append((key, source, target))
    if not verified or len(wrong) / verified <= ALIGN_TOLERANCE:
        return ic.Check("source and target on the same row", True,
                        f"{verified - len(wrong)} of {verified} pairs checked "
                        f"against the file(s) line up")
    return ic.Check("source and target on the same row", False,
                    f"{len(wrong)} of {verified} pairs take the target from a "
                    f"different row than the source (or than the key). Join "
                    f"on the key column, not on row order",
                    [f"{k}: {s[:40]!r} paired with {t[:40]!r}"
                     for k, s, t in wrong[:6]])


def check_pairs(pairs: Sequence[tuple], *, paths: Sequence[Path],
                source_lang: Optional[str], target_lang: Optional[str],
                second_run: Optional[Sequence[tuple]] = None
                ) -> ic.CheckReport:
    """Every check on one reading of (key, source, target, location)."""
    indexes = _indexes(paths)
    sources = [(k, s) for k, s, _t, _l in pairs]
    checks = [ic._check_keys(
        [(k, f"{s}\x1f{t}") for k, s, t, _l in pairs],
        None if second_run is None else
        [{"key": k, "text": f"{s}\x1f{t}"} for k, s, t, _l in second_run])]
    source_index = _holding(indexes, [s for _k, s in sources])
    if source_lang:
        checks.append(ic._check_script(sources, source_index, source_lang)
                      if source_index else _script_only(sources, source_lang))
    if source_index is not None:
        checks.append(_check_rows_read(sources, source_index,
                                       "every source row read"))
    checks.append(_check_paired(pairs))
    if target_lang:
        checks.append(_check_target_script(pairs, target_lang))
    checks += [_check_not_copied(pairs), _check_placeholders(pairs),
               _check_aligned(pairs, indexes)]
    return ic.CheckReport(checks)


def _script_only(items, lang: str) -> ic.Check:
    """The source-script check without a sheet to point at."""
    class _Nowhere:
        def locate(self, _text):
            return None
    return ic._check_script(items, _Nowhere(), lang)


# ------------------------------------------------------------ pairs task

def read_pairs(provider: Optional[Provider], paths: Sequence[Path], *,
               source_lang: Optional[str] = None,
               target_lang: Optional[str] = None, context: str = "",
               start_from: Optional[str] = None, root=None,
               tenant: str = "default",
               max_attempts: int = MAX_ATTEMPTS) -> ReadResult:
    """Pairs from a bilingual file or a source + target export. A stored
    script (`start_from`) that still passes is reused without a model
    call; one that no longer passes is revised."""
    paths = [Path(p) for p in paths]
    templates = _templates(["pairs-two-file-join", "pairs-bilingual-columns"],
                           root=root, tenant=tenant)
    head = ["FILES, in argv order: "
            + ", ".join(f"argv[{n}]={p.name}" for n, p in enumerate(paths, 1))]
    if source_lang or target_lang:
        head.append(f"LANGUAGES: source {source_lang or 'unknown'}, target "
                    f"{target_lang or 'unknown'}.")
    if context:
        head.append(f"INSTRUCTIONS:\n{context}")

    def attempt(script: str):
        def once():
            try:
                return validate_pairs(_run(script, paths), str(paths[0]))
            except UnsatisfiableInput as err:
                raise _Unsatisfiable(str(err)) from None
        first, second = once(), once()
        return first, check_pairs(first, paths=paths, source_lang=source_lang,
                                  target_lang=target_lang, second_run=second)

    task = Task(kind="pairs", system=PAIR_SYSTEM,
                prompt=lambda prev, fb: _prompt(head, paths, templates,
                                                prev, fb),
                attempt=attempt, max_attempts=max_attempts)
    names = ", ".join(p.name for p in paths)
    try:
        done = _loop(provider, task, start_from)
    except _Unsatisfiable as err:
        raise UnsatisfiableInput(str(err)) from None
    except TaskFailed as err:
        raise ReadFailed(f"{names}: no script read the pairs correctly in "
                         f"{max_attempts} attempts. Still wrong:\n"
                         f"{err.feedback}") from None
    return _result(done, paths, PAIR_SYSTEM, provider, templates)


# ----------------------------------------------------- glossary reviews

def _check_review(rows, *, path: Path, source_lang: Optional[str],
                  target_lang: Optional[str], second_run) -> ic.CheckReport:
    indexes = _indexes([path])
    terms = [(r.term, r.term) for r in rows]
    checks = []
    first = [r.model_dump() for r in rows]
    if second_run is not None and first != [r.model_dump() for r in second_run]:
        checks.append(ic.Check("stable", False, "two runs on the same file "
                               "gave different rows; read in file order"))
    index = _holding(indexes, [t for t, _ in terms])
    if source_lang:
        checks.append(ic._check_script(terms, index, source_lang) if index
                      else _script_only(terms, source_lang))
    if index is not None:
        checks.append(_check_rows_read(terms, index, "every term row read"))
    pairs = [(r.term, r.term, r.final or r.suggested or "", "")
             for r in rows]
    if target_lang:
        check = _check_target_script(pairs, target_lang)
        checks.append(ic.Check("translations in the target language",
                               check.passed, check.message, check.examples))
    finals = [(r.term, r.term, r.final, "") for r in rows if r.final]
    if finals:
        aligned = _check_aligned(finals, indexes)
        checks.append(ic.Check("term and translation on the same row",
                               aligned.passed, aligned.message,
                               aligned.examples))
    return ic.CheckReport(checks or [ic.Check("shape", True, "rows read")])


def read_review_rows(provider: Optional[Provider], path: Path, *,
                     source_lang: Optional[str] = None,
                     target_lang: Optional[str] = None,
                     start_from: Optional[str] = None, root=None,
                     tenant: str = "default",
                     max_attempts: int = MAX_ATTEMPTS) -> ReadResult:
    """Glossary review rows from a locked term sheet or a change table."""
    from .glossary_import import validate_review_stdout
    path = Path(path)
    head = [f"FILE: argv[1]={path.name}"]
    if source_lang or target_lang:
        head.append(f"LANGUAGES: terms in {source_lang or 'unknown'}, "
                    f"translations in {target_lang or 'unknown'}.")

    def attempt(script: str):
        first = validate_review_stdout(_run(script, [path]), str(path))
        second = validate_review_stdout(_run(script, [path]), str(path))
        return first, _check_review(first, path=path, source_lang=source_lang,
                                    target_lang=target_lang, second_run=second)

    task = Task(kind="glossary-review", system=REVIEW_SYSTEM,
                prompt=lambda prev, fb: _prompt(head, [path], [], prev, fb),
                attempt=attempt, max_attempts=max_attempts)
    try:
        done = _loop(provider, task, start_from)
    except TaskFailed as err:
        raise ReadFailed(f"{path.name}: no script read the review rows "
                         f"correctly in {max_attempts} attempts. Still "
                         f"wrong:\n{err.feedback}") from None
    return _result(done, [path], REVIEW_SYSTEM, provider, [])


def _result(done, paths: Sequence[Path], system: str,
            provider: Optional[Provider],
            templates: List[Tuple[str, str]]) -> ReadResult:
    digest = hashlib.sha256()
    for p in paths:
        digest.update(Path(p).read_bytes())
    record = AdapterRecord(
        suffix=Path(paths[0]).suffix, script=done.script,
        attempts=done.attempts, sample_sha256=digest.hexdigest(),
        record_count=len(done.output), layout=layout_fingerprint(paths[0]),
        checks=done.report.as_dict(),
        templates=[tid for tid, _ in templates])
    fingerprint = (model_fingerprint(provider, system)
                   if provider is not None and done.fingerprint == "stored"
                   else done.fingerprint)
    return ReadResult(record, done.output, done.report, fingerprint,
                      done.prompts)


__all__ = ["PAIR_SYSTEM", "REVIEW_SYSTEM", "ReadFailed", "ReadResult",
           "check_pairs", "read_pairs", "read_review_rows"]
