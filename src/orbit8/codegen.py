"""Adapter-Writer: agent-generated ingest adapters for unknown formats.

When a source file arrives in a format `ingest.ADAPTERS` doesn't cover, the
Adapter-Writer agent sees a SAMPLE of the raw bytes plus the output
contract, writes a short stdlib-only Python script, and the Controller runs
it through the sandbox with a validate-retry loop (≤ MAX_ATTEMPTS, each
retry fed the previous error).

The generated script is stored as an s1 artifact with a model fingerprint —
a human can inspect exactly what code produced the ingest, and INCREMENTAL
deltas re-run the SAME adapter deterministically instead of regenerating.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import List, Optional, Tuple

from pydantic import Field

from .llm import Provider, model_fingerprint
from .sandbox import run_sandboxed
from . import prompts
from .schemas import SourceString, Strict

MAX_ATTEMPTS = 3
SAMPLE_BYTES = 4096


class UnsatisfiableInput(ValueError):
    """The INPUT cannot produce valid output, however the adapter is written.

    Distinct from an ordinary validation failure, which means the generated
    code was wrong and a retry may fix it. Retrying an unsatisfiable input
    just spends model calls to fail identically — the observed case took
    ~190 seconds and four calls trying to pair a single-language file with
    itself. Raised from a validator, this ends the loop after one attempt
    and reports what the operator must change.
    """


class AdapterRecord(Strict):
    """The auditable artifact: which code ingested this format."""
    suffix: str
    script: str
    attempts: int
    sample_sha256: str
    record_count: int
    # The layout this script was written for (`layout_fingerprint`). Older
    # records have none; they are never reused for a file whose layout
    # cannot be shown to match.
    layout: Optional[str] = None
    # #63: the semantic checks it passed, and the templates it started from
    checks: Optional[dict] = None
    templates: List[str] = Field(default_factory=list)
    # #64: a person confirms what the script reads before ingest uses it
    # (web jobs). The first records, for the Sources page.
    sample: List[dict] = Field(default_factory=list)
    confirmed_by: Optional[str] = None
    confirmed_at: Optional[str] = None
    #: "agent" (written for this job) or "library" (the client's
    #: confirmed script for this layout, reused without a model call)
    origin: Optional[str] = None
    #: what people said was wrong, oldest first; each produced a revision
    corrections: List[str] = Field(default_factory=list)


ADAPTER_SYSTEM = prompts.text("adapter.system")


def _strip_fences(code: str) -> str:
    return re.sub(r"^```(?:python)?\s*|\s*```$", "", code.strip(), flags=re.M)


def _sample_of(raw: bytes) -> str:
    """Text files: raw head. Zip containers (docx/xlsx): member listing plus
    heads of the content-bearing XML parts, so the agent sees the actual
    structure instead of compressed bytes.

    Dispatches on the BYTES, not the filename — a mislabelled .xlsx is
    still a zip, and the extension was never consulted.
    """
    if not raw.startswith(b"PK\x03\x04"):
        return raw[:SAMPLE_BYTES].decode("utf-8", "replace")
    import io
    import zipfile
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        return raw[:SAMPLE_BYTES].decode("utf-8", "replace")
    names = archive.namelist()
    parts = [f"(zip archive; members: {', '.join(names[:30])})"]
    interesting = [n for n in names
                   if n in ("word/document.xml", "xl/sharedStrings.xml",
                            "xl/workbook.xml")
                   or re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)]
    budget = SAMPLE_BYTES
    for name in interesting[:4]:
        # Read only the head: read() would inflate the whole member, and a
        # sheet can expand to gigabytes.
        with archive.open(name) as member:
            head = member.read(budget // max(1, len(interesting[:4])))
        parts.append(f"--- {name} (head) ---\n"
                     + head.decode("utf-8", "replace"))
    return "\n".join(parts)[:SAMPLE_BYTES * 2]


def _write_converter(provider: Provider, system_prompt: str, suffix: str,
                     sample: str, previous_script: Optional[str],
                     previous_error: Optional[str],
                     context: str = "") -> Tuple[str, str]:
    sections = []
    if context:
        # What the adapter was previously denied. Told only "find the
        # source and target columns in this file", it answered correctly
        # for a single-language export — one text column into `source`,
        # `target` empty — and the result was useless. The file NAMES and
        # the job's languages are what make the layout legible.
        sections.append(context)
    sections.append(f"Input format: a {suffix!r} file. First "
                    f"{SAMPLE_BYTES} bytes of a real example:"
                    f"\n---\n{sample}\n---")
    if previous_script:
        sections.append("Your previous adapter:\n" + previous_script)
        sections.append("It FAILED with:\n" + (previous_error or "unknown")
                        + "\n" + prompts.text("adapter.retry"))
    else:
        sections.append("Write the adapter now. Output ONLY the Python code.")
    raw = provider.complete(system_prompt, "\n\n".join(sections),
                            temperature=0.0, max_tokens=2500)
    return _strip_fences(raw), model_fingerprint(provider, system_prompt)


def validate_stdout(stdout: str, file_ref: str) -> List[SourceString]:
    """Wall 2: only validated data crosses out of the sandbox."""
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as err:
        raise ValueError(f"stdout is not valid JSON: {err}") from err
    if not isinstance(data, list) or not data:
        raise ValueError("expected a non-empty JSON array of "
                         '{"key", "text"} objects')
    records, seen = [], set()
    for i, item in enumerate(data):
        if (not isinstance(item, dict)
                or not isinstance(item.get("key"), str)
                or not isinstance(item.get("text"), str)):
            raise ValueError(f'item {i} is not {{"key": str, "text": str}}: '
                             f"{str(item)[:120]}")
        if item["key"] in seen:
            raise ValueError(f"duplicate key {item['key']!r} at item {i}")
        seen.add(item["key"])
        if item["text"].strip():
            records.append(SourceString(key=item["key"], text=item["text"],
                                        file_ref=file_ref))
    if not records:
        raise ValueError("adapter produced zero non-empty texts")
    return records


def run_converter(script: str, path, validate) -> list:
    """Deterministic re-run of a stored converter script.

    ``path`` is one file or a sequence — a stored adapter must be re-run
    against the same shape of input it was generated for.
    """
    paths = ([Path(path)] if isinstance(path, (str, Path))
             else [Path(p) for p in path])
    result = run_sandboxed(script, paths)
    if not result.ok:
        raise ValueError(f"adapter failed (rc={result.returncode}"
                         f"{', timeout' if result.timed_out else ''}): "
                         f"{result.stderr[:500]}")
    return validate(result.stdout, str(paths[0]))


def generate_converter(provider: Provider, path, *,
                       system_prompt: str, validate,
                       context: str = "",
                       max_attempts: int = MAX_ATTEMPTS
                       ) -> Tuple[AdapterRecord, list, str]:
    """The generic generate → sandbox → validate → retry loop.

    ``validate(stdout, file_ref) -> list`` is the caller's Wall-2 contract;
    different converters (source-string ingest, translation pairs, …)
    supply their own system prompt and validator.

    ``path`` is one file or a sequence of them. Several exist because the
    converter often has to see more than one to do its job — a per-locale
    export keeps the source text and the translation in separate files,
    and an adapter shown one at a time cannot pair them no matter how
    capable the model is. ``context`` carries what the filenames alone do
    not say: which language is the source, which target is wanted.
    """
    paths = ([Path(path)] if isinstance(path, (str, Path))
             else [Path(p) for p in path])
    primary = paths[0]
    raw = primary.read_bytes()
    if len(paths) == 1:
        sample = _sample_of(raw)
    else:
        # Every file gets a sample, labelled with its real name and its
        # argv position — the name is usually what identifies the locale
        # ("Game_ja.xlsx"), and the position is how the script reaches it.
        sample = "\n\n".join(
            f"=== argv[{index + 1}] — {each.name} ===\n"
            + _sample_of(each.read_bytes())
            for index, each in enumerate(paths))
    script: Optional[str] = None
    error: Optional[str] = None
    fingerprint = ""
    for attempt in range(1, max_attempts + 1):
        script, fingerprint = _write_converter(
            provider, system_prompt, primary.suffix, sample, script, error,
            context=context)
        result = run_sandboxed(script, paths)
        if not result.ok:
            error = (f"exit code {result.returncode}"
                     f"{' (timeout)' if result.timed_out else ''}; "
                     f"stderr: {result.stderr[:800]}")
            continue
        try:
            records = validate(result.stdout, str(primary))
        except UnsatisfiableInput:
            # Not a code defect — no rewrite of the adapter can fix the
            # input it was given, so stop rather than pay for two more
            # identical failures.
            raise
        except ValueError as err:
            error = f"output validation failed: {err}"
            continue
        record = AdapterRecord(
            suffix=primary.suffix, script=script, attempts=attempt,
            sample_sha256=hashlib.sha256(raw).hexdigest(),
            record_count=len(records))
        return record, records, fingerprint
    raise RuntimeError(
        f"adapter generation failed after {max_attempts} attempts for "
        f"{', '.join(p.name for p in paths)}; last error: {error}")


_QUOTED_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'')
_TOKEN_RE = re.compile(r"Q|\w+|\t|\S")
FINGERPRINT_LINES = 50
SKELETON_TOKENS = 3


def _line_skeleton(line: str) -> str:
    """How a line STARTS — its key, separator and quoting — plus its tab
    count, never the punctuation inside the text.

    Quoted strings become `Q`, word runs `w`; spaces are dropped; the first
    SKELETON_TOKENS tokens are kept. So `"START" = "Start";` and
    `"HELLO" = "Hello there, friend";` are both `Q=Q`, and `DLG_1 = 你好，
    旅人。` is `w=w` whatever its sentence punctuation.
    """
    line = _QUOTED_RE.sub("Q", line.strip())
    tokens = [("w" if t[0].isalnum() or t[0] == "_" else t)
              if t != "Q" else "Q"
              for t in _TOKEN_RE.findall(line)]
    collapsed = [t for i, t in enumerate(tokens)
                 if not (t == "w" and i and tokens[i - 1] == "w")]
    return "".join(collapsed[:SKELETON_TOKENS]) + f"|t{line.count(chr(9))}"


def _text_skeleton(raw: bytes) -> List[str]:
    """The set of line skeletons over the first non-empty lines."""
    text = raw.decode("utf-8", "replace")
    lines = [line for line in text.splitlines() if line.strip()]
    return sorted({_line_skeleton(line)
                   for line in lines[:FINGERPRINT_LINES]})


def layout_fingerprint(path) -> str:
    """A short id for the LAYOUT of a file, not its content.

    The stored adapter used to be keyed by suffix alone, so a second
    unknown .xlsx layout in the same job silently re-ran the first file's
    script, and the re-run validates only the output's shape. Two files
    share a fingerprint only when they share:

    - spreadsheets: sheet names, the first non-empty row of each sheet
      (usually the header) and the column count of its first rows;
    - anything else: the suffix and how its first lines start
      (`_line_skeleton`: key, separator, quoting, tab count).

    A file that cannot be read structurally falls back to its content
    hash — a missed reuse costs one model call, a wrong reuse corrupts
    the job's strings without any error.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    parts: List[str] = [suffix]
    try:
        from .source_formats import TABULAR, sheets_of
        if suffix in TABULAR:
            for name, rows in sorted(sheets_of(path).items()):
                non_empty = [r for r in rows if any(str(c).strip() for c in r)]
                first = [str(c).strip() for c in (non_empty[0] if non_empty
                                                   else [])]
                width = max((len(r) for r in non_empty[:10]), default=0)
                parts.append(json.dumps([name, first, width],
                                        ensure_ascii=False))
        else:
            parts.extend(_text_skeleton(path.read_bytes()))
    except Exception:                          # unreadable: never reuse
        parts = [suffix, hashlib.sha256(path.read_bytes()).hexdigest()]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:12]


def adapter_name(path) -> str:
    """Artifact name of the stored source adapter for this file's layout."""
    suffix = Path(path).suffix.lower().replace(".", "_") or "_none"
    return f"adapter{suffix}_{layout_fingerprint(path)}"


def source_context(path, *, source_lang: str, target_locales: List[str],
                   game: str = "", notes: str = "") -> str:
    """What the source adapter was denied: whose file this is and which
    language its strings are in. Without it a bilingual sheet's adapter
    has to guess which column is the source."""
    lines = ["This file belongs to a game-localization job"
             + (f" for {game!r}" if game else "") + ".",
             f"File name: {Path(path).name}.",
             f"The SOURCE language is {source_lang}: extract only the "
             f"{source_lang} text. Translations into "
             f"{', '.join(target_locales) or 'other languages'} may also "
             f"be present in the file; do not extract them."]
    if notes:
        lines.append(f"Operator notes for this job: {notes}")
    return "\n".join(lines)


def run_adapter(script: str, path, validate=None):
    """Re-run a STORED adapter (INCREMENTAL path).

    `validate` selects the contract: the default ingest one ({key, text}),
    or `validate_pairs` for a bilingual adapter ({key, source, target}).
    A stored script is re-run against the same wall it was generated
    behind — reuse must not become a way around validation.
    """
    return run_converter(script, path, validate or validate_stdout)


def generate_adapter(provider: Provider, path: Path, *, context: str = ""
                     ) -> Tuple[AdapterRecord, List[SourceString], str]:
    """Ingest wrapper over the generic loop. `context` (`source_context`)
    tells the adapter which language is the source."""
    record, records, fingerprint = generate_converter(
        provider, path, system_prompt=ADAPTER_SYSTEM,
        validate=validate_stdout, context=context)
    record = record.model_copy(update={"layout": layout_fingerprint(path)})
    return record, records, fingerprint


# ---------------------------------------------- bilingual (LQA) adapters

BILINGUAL_SYSTEM = prompts.text("adapter.bilingual_system")


def validate_pairs(stdout: str, file_ref: str) -> List[tuple]:
    """Wall 2 for bilingual adapters: only validated pairs cross out.

    Mirrors `validate_stdout`, with one deliberate difference — an EMPTY
    target is kept rather than dropped. For ingest an empty string is
    noise; for LQA it is the finding.
    """
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as err:
        raise ValueError(f"stdout is not valid JSON: {err}") from err
    if not isinstance(data, list) or not data:
        raise ValueError('expected a non-empty JSON array of '
                         '{"key", "source", "target"} objects')
    pairs, seen = [], set()
    for i, item in enumerate(data):
        if (not isinstance(item, dict)
                or not isinstance(item.get("key"), str)
                or not isinstance(item.get("source"), str)
                or not isinstance(item.get("target"), str)):
            raise ValueError(
                f'item {i} is not {{"key": str, "source": str, '
                f'"target": str}}: {str(item)[:120]}')
        if item["key"] in seen:
            raise ValueError(f"duplicate key {item['key']!r} at item {i}")
        seen.add(item["key"])
        if item["source"].strip():
            pairs.append((item["key"], item["source"], item["target"],
                          file_ref))
    if not pairs:
        raise ValueError("no rows with source text")
    if not any(key_source_target[2].strip() for key_source_target in pairs):
        # Every target empty is a fact about the INPUT, not a defect in the
        # generated code — so it must not be retried. Raising it as an
        # UnsatisfiableInput stops the loop after ONE attempt instead of
        # three: the observed case burned ~190s and four LLM calls trying
        # to pair a single-language file with itself, which no adapter can
        # do however it is written.
        raise UnsatisfiableInput(
            f"all {len(pairs)} rows have an empty target — the file(s) "
            f"given hold ONE language. Pass BOTH the source export and "
            f"the target export so they can be paired on key.")
    return pairs
