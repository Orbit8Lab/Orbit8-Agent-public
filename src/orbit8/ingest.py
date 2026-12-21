"""Stage 1 — Ingest. 100% deterministic, therefore NOT a LangGraph graph
(design §2: resist the urge to wrap everything uniformly; a checkpointer
round-trip on a pure transform buys nothing).

All formats funnel into SourceString records; dedup assigns stable synthetic
uids (`u0000`, …). The wordcount in the report is load-bearing: it drives
quoting at G0 revisions and tester-hour allocation in Stage 6.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .grouping import derive_groups, group_stats
from .schemas import IngestReport, SourceString, UniqueString


def ingest_json(path: Path) -> List[SourceString]:
    """Flat JSON object mapping key -> source text."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(
            isinstance(v, str) for v in data.values()):
        raise ValueError(f"{path}: expected a flat JSON object of strings")
    return [SourceString(key=k, text=v, file_ref=str(path))
            for k, v in data.items()]


def ingest_po(path: Path) -> List[SourceString]:
    """A .po as source strings: msgid is the text, the `#:` reference
    (an Unreal widget/asset path, or a source file and line) the
    context. Keys follow `po_file`: a unique msgctxt (Unreal), else a
    hash of msgctxt + msgid (plain gettext)."""
    from .po_file import read_po
    return [SourceString(key=e.key, text=e.msgid, context=e.location or None,
                         file_ref=str(path))
            for e in read_po(Path(path))]


ADAPTERS = {".json": ingest_json, ".po": ingest_po}


def ingest_any(path: Path, fallback=None, *, mapping: Optional[dict] = None,
               source_lang: Optional[str] = None) -> List[SourceString]:
    """Built-in readers (source_formats: JSON, .po, XLIFF, TMX, Excel,
    CSV, engine files…) never touch the LLM. `mapping` says which columns
    of a spreadsheet are what. `fallback(path)` handles any other suffix —
    the Controller passes the sandboxed adapter-writer here (codegen.py)."""
    from .source_formats import (SUPPORTED, TABULAR, FormatError,
                                 read_source)
    suffix = Path(path).suffix.lower()
    if suffix in SUPPORTED:
        try:
            return read_source(Path(path), mapping=mapping,
                               source_lang=source_lang)
        except FormatError as err:
            # A spreadsheet whose columns nobody confirmed, and whose
            # layout we cannot guess with confidence: the adapter-writer
            # gets a try before giving up (the web asks a person first).
            if (fallback is not None and mapping is None
                    and suffix in TABULAR):
                return fallback(Path(path))
            raise ValueError(f"{Path(path).name}: {err}") from None
    if fallback is not None:
        return fallback(Path(path))
    raise ValueError(f"unsupported source format {suffix!r} "
                     f"(supported: {', '.join(sorted(SUPPORTED))})")


def dedup(records: List[SourceString]) -> List[UniqueString]:
    """Stable synthetic uids; fan-out to game keys only at emission.

    Each unique string also carries the conversation it came from
    (``group_id``/``seq``, derived from key structure by grouping.py) so
    story batching can keep an exchange together. A string appearing in
    several places keeps its FIRST occurrence's position, which is the one
    that decides where the exchange it opens begins.
    """
    groups = derive_groups([r.key for r in records])
    by_text: Dict[str, List[str]] = {}
    context: Dict[str, str] = {}
    origin: Dict[str, tuple] = {}
    for record in records:
        by_text.setdefault(record.text, []).append(record.key)
        if record.context and record.text not in context:
            context[record.text] = record.context
        if record.text not in origin:
            origin[record.text] = groups.get(record.key, (None, None))
    out = []
    for i, (text, keys) in enumerate(by_text.items()):
        group, seq = origin.get(text, (None, None))
        out.append(UniqueString(
            uid=f"u{i:04d}", text=text, keys=keys,
            context=context.get(text),
            group_id=None if group == "_ungrouped" else group,
            seq=seq))
    return out


def run_ingest(source_files: List[Path], fallback=None, *,
               mappings: Optional[Dict[str, dict]] = None,
               source_lang: Optional[str] = None
               ) -> Tuple[List[SourceString], List[UniqueString],
                          IngestReport]:
    """`mappings`: spreadsheet column mappings keyed by the file path as
    given. A key two files use for DIFFERENT text is renamed
    `<file>::<key>` (source_formats.namespaced) so neither is lost."""
    from .source_formats import namespaced
    per_file: Dict[str, int] = {}
    groups = []
    names = [Path(p).name for p in source_files]
    for path in source_files:
        found = ingest_any(path, fallback=fallback,
                           mapping=(mappings or {}).get(str(path)),
                           source_lang=source_lang)
        label = (Path(path).name if names.count(Path(path).name) == 1
                 else str(path))
        groups.append((label, found))
        per_file[str(path)] = len(found)
    records, clashes = namespaced(groups)
    if not records:
        raise ValueError("no records ingested")
    uniques = dedup(records)
    report = IngestReport(
        total_records=len(records),
        unique_strings=len(uniques),
        total_chars=sum(len(u.text) for u in uniques),
        dedup_ratio=round(1 - len(uniques) / len(records), 4),
        per_file=per_file,
        # Grouping that silently produced 400 conversations of one is a
        # failure that looks like success — so it is reported, not assumed.
        grouping=group_stats([r.key for r in records]),
        key_clashes=clashes)
    return records, uniques, report
