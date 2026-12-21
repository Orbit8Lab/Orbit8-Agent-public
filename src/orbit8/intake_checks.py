"""Intake: a structural profile of a source file, and semantic checks on
any extraction from it (#62, part 1 of #53). Deterministic: no model.

Today the adapter writer sees the first 4 KB of a file (for an .xlsx,
compressed XML) and its output is checked only for shape: JSON, a key and
a text per item, unique keys. A script that reads the wrong column, the
header row, or half the rows passes. This module gives the intake loop
(#63) what it needs on both sides:

- `profile(path)`: what the file looks like. Workbooks: every sheet, its
  size, rows from the top, middle and bottom, merged cells. XML: the tag
  tree with counts. Text: encoding and line patterns.
- `check_extraction(records, …)`: whether an extraction is right. Each
  check fails with concrete examples naming rows ("rows 14–20 of sheet
  UI are Japanese, but the source is zh"), which is the feedback a retry
  needs. Checks: source-language script, header or blank rows extracted,
  coverage of the column it read, keys unique and stable across two runs,
  placeholders and tags intact, agreement with the built-in reader.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import source_formats as sf

WINDOW = 8                 # rows shown from the top, middle and bottom
MAX_MERGED = 20
MAX_XML_PATHS = 40
MAX_EXAMPLES = 6
#: Share of records allowed to fail a check before it fails.
SCRIPT_TOLERANCE = 0.1
COVERAGE_TOLERANCE = 0.02
VERBATIM_TOLERANCE = 0.05

_TOKEN_RE = re.compile(r"\{[^{}\s]{0,40}\}|%(?:\d+\$)?[-+ #0]*\d*(?:\.\d+)?[sdif@]"
                       r"|</?[A-Za-z][\w:-]*[^<>]*>|\\n|\[[A-Za-z_]+\]")


# ------------------------------------------------------------- profile

def _windows(rows: List[List[str]]) -> Dict[str, List[Tuple[int, List[str]]]]:
    numbered = [(i + 1, r) for i, r in enumerate(rows)
                if any(str(c).strip() for c in r)]
    if len(numbered) <= 3 * WINDOW:
        return {"all": numbered}
    mid = len(numbered) // 2
    return {"top": numbered[:WINDOW],
            "middle": numbered[mid - WINDOW // 2: mid + WINDOW // 2],
            "bottom": numbered[-WINDOW:]}


def _merged(path: Path) -> Dict[str, List[str]]:
    if path.suffix.lower() not in (".xlsx", ".xlsm"):
        return {}
    try:
        from openpyxl import load_workbook
        wb = load_workbook(path, read_only=False, data_only=True)
    except Exception:
        return {}
    out = {}
    for ws in wb.worksheets:
        ranges = [str(r) for r in ws.merged_cells.ranges][:MAX_MERGED]
        if ranges:
            out[ws.title] = ranges
    return out


def _xml_tree(path: Path) -> Dict[str, Any]:
    root = sf._xml_root(path)
    counts: Counter = Counter()
    attrs: Dict[str, set] = defaultdict(set)

    def walk(el, prefix: str, depth: int) -> None:
        name = f"{prefix}/{sf._local(el.tag)}"
        counts[name] += 1
        for key in el.attrib:
            attrs[name].add(key.split("}")[-1])
        if depth < 6:
            for child in el:
                walk(child, name, depth + 1)

    walk(root, "", 0)
    return {"root": sf._local(root.tag),
            "paths": [{"path": p, "count": n,
                       "attributes": sorted(attrs.get(p, ()))}
                      for p, n in counts.most_common(MAX_XML_PATHS)]}


def _detect_encoding(raw: bytes) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    for enc in ("utf-8", "gb18030", "shift_jis", "cp1252"):
        try:
            raw.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return "latin-1"


def profile(path: Path) -> Dict[str, Any]:
    """What the file looks like, for the intake agent to read."""
    path = Path(path)
    suffix = path.suffix.lower()
    info: Dict[str, Any] = {"file": path.name, "suffix": suffix,
                            "bytes": path.stat().st_size}
    if suffix in sf.TABULAR:
        sheets = []
        for name, rows in sf.sheets_of(path).items():
            width = max((len(r) for r in rows), default=0)
            sheets.append({"sheet": name, "rows": len(rows), "columns": width,
                           "windows": _windows(rows)})
        info.update(kind="workbook", sheets=sheets, merged=_merged(path))
        return info
    raw = path.read_bytes()
    if raw.lstrip()[:1] == b"<" or suffix in (".xml", ".xliff", ".xlf",
                                               ".resx", ".tmx"):
        try:
            info.update(kind="xml", tree=_xml_tree(path))
            return info
        except Exception:
            pass
    encoding = _detect_encoding(raw)
    text = raw.decode(encoding, errors="replace")
    lines = text.splitlines()
    from .codegen import _line_skeleton
    patterns: Counter = Counter()
    example: Dict[str, Tuple[int, str]] = {}
    for n, line in enumerate(lines, 1):
        if line.strip():
            sk = _line_skeleton(line)
            patterns[sk] += 1
            example.setdefault(sk, (n, line[:120]))
    info.update(kind="text", encoding=encoding, lines=len(lines),
                patterns=[{"skeleton": sk, "count": c,
                           "example_line": example[sk][0],
                           "example": example[sk][1]}
                          for sk, c in patterns.most_common(12)],
                head=[(i + 1, line[:160]) for i, line in enumerate(lines[:WINDOW])])
    return info


def profile_text(info: Dict[str, Any]) -> str:
    """The profile as compact text for a prompt."""
    out = [f"File {info['file']} ({info['suffix']}, {info['bytes']} bytes, "
           f"{info.get('kind')})"]
    if info.get("kind") == "workbook":
        for sheet in info["sheets"]:
            out.append(f"Sheet {sheet['sheet']!r}: {sheet['rows']} rows × "
                       f"{sheet['columns']} columns")
            for label, rows in sheet["windows"].items():
                out.append(f"  [{label}]")
                for n, row in rows:
                    cells = " | ".join(str(c)[:40] for c in row)
                    out.append(f"  row {n}: {cells}")
        for sheet, ranges in (info.get("merged") or {}).items():
            out.append(f"Merged cells in {sheet!r}: {', '.join(ranges)}")
    elif info.get("kind") == "xml":
        out.append(f"Root <{info['tree']['root']}>; element paths with counts:")
        for p in info["tree"]["paths"]:
            attrs = f" @{','.join(p['attributes'])}" if p["attributes"] else ""
            out.append(f"  {p['path']} ×{p['count']}{attrs}")
    else:
        out.append(f"Encoding {info.get('encoding')}, {info.get('lines')} lines. "
                   f"Line patterns (count, first line):")
        for p in info.get("patterns", []):
            out.append(f"  {p['skeleton']} ×{p['count']} "
                       f"(line {p['example_line']}: {p['example']})")
    return "\n".join(out)


# -------------------------------------------------------------- checks

@dataclass
class Check:
    name: str
    passed: bool
    message: str
    examples: List[str] = field(default_factory=list)


@dataclass
class CheckReport:
    checks: List[Check]

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    def failed(self) -> List[Check]:
        return [c for c in self.checks if not c.passed]

    def feedback(self) -> str:
        """What a retry should be told: each failed check with examples."""
        lines = []
        for c in self.failed():
            lines.append(f"- {c.name}: {c.message}")
            lines.extend(f"    e.g. {e}" for e in c.examples[:MAX_EXAMPLES])
        return "\n".join(lines) or "all checks passed"

    def as_dict(self) -> Dict[str, Any]:
        return {"passed": self.passed,
                "checks": [c.__dict__ for c in self.checks]}


def ranges(numbers: Iterable[int]) -> str:
    """[3,4,5,9,11,12] -> '3–5, 9, 11–12'."""
    ns = sorted(set(numbers))
    out: List[str] = []
    start = prev = None
    for n in ns:
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append(f"{start}" if start == prev else f"{start}–{prev}")
            start = prev = n
    if start is not None:
        out.append(f"{start}" if start == prev else f"{start}–{prev}")
    return ", ".join(out)


# scripts ------------------------------------------------------------

_EXPECTED_SCRIPT = {"zh": {"Han"}, "ja": {"Han", "Kana"}, "ko": {"Hangul"},
                    "ru": {"Cyrillic"}, "uk": {"Cyrillic"}, "th": {"Thai"},
                    "ar": {"Arabic"}, "he": {"Hebrew"}}
_SCRIPT_NAMES = {"Han": "Chinese characters", "Kana": "Japanese",
                 "Hangul": "Korean", "Latin": "Latin-script text",
                 "Cyrillic": "Cyrillic", "Thai": "Thai", "Arabic": "Arabic",
                 "Hebrew": "Hebrew"}


def _char_script(ch: str) -> Optional[str]:
    o = ord(ch)
    if 0x3040 <= o <= 0x30FF or 0x31F0 <= o <= 0x31FF or 0xFF66 <= o <= 0xFF9F:
        return "Kana"
    if 0xAC00 <= o <= 0xD7AF or 0x1100 <= o <= 0x11FF or 0x3130 <= o <= 0x318F:
        return "Hangul"
    if 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF or 0xF900 <= o <= 0xFAFF:
        return "Han"
    if not ch.isalpha():
        return None
    name = unicodedata.name(ch, "")
    for script in ("LATIN", "CYRILLIC", "THAI", "ARABIC", "HEBREW"):
        if name.startswith(script):
            return script.title()
    return None


def script_of(text: str) -> Optional[str]:
    """The text's dominant script; Japanese wins over Han when kana is
    present (Japanese is written with both)."""
    counts = Counter(s for s in map(_char_script, _TOKEN_RE.sub(" ", text)) if s)
    if not counts:
        return None
    if counts.get("Kana"):
        return "Kana"
    return counts.most_common(1)[0][0]


def _expected(source_lang: str) -> set:
    base = (source_lang or "").split("-")[0].lower()
    return _EXPECTED_SCRIPT.get(base, {"Latin"})


# where each text sits in the file -------------------------------------

class _Index:
    """Cells (workbooks) or lines (text) holding each exact text."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.kind = "other"
        self.where: Dict[str, List[Tuple[str, int, int]]] = defaultdict(list)
        self.sheets: Dict[str, List[List[str]]] = {}
        suffix = self.path.suffix.lower()
        if suffix in sf.TABULAR:
            self.kind = "workbook"
            self.sheets = sf.sheets_of(self.path)
            for sheet, rows in self.sheets.items():
                for r, row in enumerate(rows, 1):
                    for c, cell in enumerate(row):
                        value = str(cell)
                        if value.strip():
                            self.where[value].append((sheet, r, c))
        else:
            try:
                text = self.path.read_text(encoding=_detect_encoding(
                    self.path.read_bytes()), errors="replace")
            except OSError:
                return
            self.kind = "text"
            self.raw = text
            for n, line in enumerate(text.splitlines(), 1):
                self.where[line.strip()].append(("", n, 0))

    def locate(self, text: str) -> Optional[Tuple[str, int, int]]:
        hits = self.where.get(text)
        if hits:
            return hits[0]
        if self.kind == "text":
            for line, places in self.where.items():
                if text and text in line:
                    return places[0]
        return None

    def contains(self, text: str) -> bool:
        if text in self.where:
            return True
        return self.kind == "text" and bool(text) and text in getattr(self, "raw", "")

    def header_cells(self) -> Dict[str, Tuple[str, int]]:
        """Header labels per sheet: the header row the built-in reader
        finds (it looks past banner rows, in the top 10), else the first
        of the top 5 non-empty rows that looks like labels."""
        out = {}
        for sheet, rows in self.sheets.items():
            header = 0
            try:
                mapping, _conf, _why = sf.propose_mapping(
                    rows, sheet=sheet, source_lang=None)
                header = mapping.header_row
            except Exception:
                header = 0
            if not header:
                filled = [r for r, row in enumerate(rows, 1)
                          if any(str(c).strip() for c in row)][:5]
                header = next((r for r in filled
                               if sf._looks_like_header(rows[r - 1:])), 0)
            if header:
                for cell in rows[header - 1]:
                    if str(cell).strip():
                        out[str(cell)] = (sheet, header)
        return out

    @staticmethod
    def place(loc: Tuple[str, int, int]) -> str:
        sheet, row, col = loc
        if not sheet:
            return f"line {row}"
        return f"sheet {sheet!r} row {row} column {sf._col_letter(col)}"


def _texts(records: Sequence[Any]) -> List[Tuple[str, str]]:
    out = []
    for r in records:
        if isinstance(r, dict):
            out.append((str(r.get("key", "")), str(r.get("text", ""))))
        else:
            out.append((r.key, r.text))
    return out


def _check_script(items, index: _Index, source_lang: str) -> Check:
    expected = _expected(source_lang)
    wrong = []
    scored = 0
    for key, text in items:
        script = script_of(text)
        if script is None:
            continue
        scored += 1
        if script not in expected:
            wrong.append((key, text, script))
    if not scored or len(wrong) / scored <= SCRIPT_TOLERANCE:
        return Check("source script", True,
                     f"{scored - len(wrong)} of {scored} texts are in the "
                     f"source language's script")
    by_script = Counter(s for _k, _t, s in wrong).most_common(1)[0][0]
    rows = defaultdict(list)
    for key, text, _s in wrong:
        loc = index.locate(text)
        if loc:
            rows[(loc[0], loc[2])].append(loc[1])
    where = "; ".join(
        f"rows {ranges(rs)} of " + (f"sheet {sheet!r} column "
                                    f"{sf._col_letter(col)}" if sheet else "the file")
        for (sheet, col), rs in sorted(rows.items()))
    return Check(
        "source script", False,
        f"{len(wrong)} of {scored} texts are {_SCRIPT_NAMES.get(by_script, by_script)}"
        f", but the source language is {source_lang}"
        + (f" ({where}). Probably the wrong column" if where else ""),
        [f"{key}: {text[:60]}" for key, text, _s in wrong[:MAX_EXAMPLES]])


def _check_headers_blank(items, index: _Index) -> Check:
    headers = index.header_cells()
    found = [(k, t, headers[t]) for k, t in items if t in headers]
    blank = [k for k, t in items if not t.strip()]
    if not found and not blank:
        return Check("no headers or blanks", True, "no header labels or "
                     "blank texts were extracted")
    parts = []
    if found:
        parts.append(f"{len(found)} header label(s) were extracted as "
                     f"strings (" + ", ".join(
                         f"{t!r} from sheet {s!r} row {r}"
                         for _k, t, (s, r) in found[:3]) + ")")
    if blank:
        parts.append(f"{len(blank)} blank text(s)")
    return Check("no headers or blanks", False, "; ".join(parts) +
                 ". Start below the header row and skip empty cells.",
                 [f"{k}: {t!r}" for k, t, _ in found[:MAX_EXAMPLES]]
                 + [f"{k}: (blank)" for k in blank[:MAX_EXAMPLES]])


def _check_coverage(items, index: _Index) -> Check:
    if index.kind != "workbook":
        return Check("coverage", True, "not a workbook: coverage not measured")
    columns: Counter = Counter()
    for _k, text in items:
        loc = index.locate(text)
        if loc:
            columns[(loc[0], loc[2])] += 1
    if not columns:
        return Check("coverage", False, "none of the extracted texts appear "
                     "in any cell of the file verbatim")
    # each sheet's header row, so the labels above the data don't count
    header_row = {sheet: row for sheet, row in index.header_cells().values()}
    extracted = {t for _k, t in items}
    missing_by: Dict[Tuple[str, int], List[int]] = {}
    filtered: List[str] = []
    expected_total = 0
    # the columns the extraction actually read: those holding >= 10% of it
    used = [col for col, n in columns.items() if n >= 0.1 * len(items)]
    for sheet, col in used:
        rows = index.sheets[sheet]
        top = header_row.get(sheet, 0)
        missing, kept = [], []
        for r, row in enumerate(rows, 1):
            if r <= top or col >= len(row):
                continue
            value = str(row[col])
            if not value.strip():
                continue
            expected_total += 1
            (kept if value in extracted else missing).append(r)
        if not missing:
            continue
        rule = _filter_rule(rows, top, col, kept, missing)
        if rule is not None:
            filtered.append(f"{len(missing)} row(s) of sheet {sheet!r} where "
                            f"column {sf._col_letter(rule[0])} is "
                            f"{', '.join(repr(v) for v in rule[1])}")
            expected_total -= len(missing)
            continue
        missing_by[(sheet, col)] = missing
    lost = sum(len(m) for m in missing_by.values())
    if not expected_total or lost / expected_total <= COVERAGE_TOLERANCE:
        return Check("coverage", True, f"{expected_total - lost} of "
                     f"{expected_total} non-empty cells in the column(s) read "
                     f"were extracted"
                     + (f"; skipped as filtered: {'; '.join(filtered)}"
                        if filtered else ""))
    where = "; ".join(f"rows {ranges(rs)} of sheet {s!r} column "
                      f"{sf._col_letter(c)}" for (s, c), rs in missing_by.items())
    sample = []
    for (s, c), rs in missing_by.items():
        for r in rs[:3]:
            sample.append(f"sheet {s!r} row {r}: {str(index.sheets[s][r - 1][c])[:60]}")
    return Check("coverage", False,
                 f"{lost} of {expected_total} non-empty cells in the column(s) "
                 f"it read were not extracted ({where}). Read every row, on "
                 f"every sheet that has this layout.", sample)


#: A filter column is categorical: few distinct values across the data.
MAX_FILTER_VALUES = 10


def _filter_rule(rows, top: int, col: int, kept: List[int],
                 missing: List[int]) -> Optional[Tuple[int, List[str]]]:
    """(column, skipped values) when the rows left out are exactly those
    whose value in some other categorical column (Type, 是否翻译) never
    occurs among the rows kept: a deliberate filter, not a partial read."""
    if not kept:
        return None

    def value(r: int, c: int) -> str:
        row = rows[r - 1]
        return str(row[c]).strip() if c < len(row) else ""

    width = max(len(rows[r - 1]) for r in kept + missing)
    for c in range(width):
        if c == col:
            continue
        everything = {value(r, c) for r in kept + missing}
        if len(everything) > MAX_FILTER_VALUES or \
                len(everything) * 2 > len(kept) + len(missing):
            continue
        skipped = {value(r, c) for r in missing}
        if skipped and not skipped & {value(r, c) for r in kept}:
            return c, sorted(skipped)
    return None


def _check_keys(items, second_run) -> Check:
    keys = [k for k, _t in items]
    dupes = [k for k, n in Counter(keys).items() if n > 1]
    if dupes:
        return Check("keys unique and stable", False,
                     f"{len(dupes)} key(s) are used more than once",
                     dupes[:MAX_EXAMPLES])
    if second_run is not None:
        first = dict(items)
        second = dict(_texts(second_run))
        changed = [k for k in set(first) | set(second)
                   if first.get(k) != second.get(k)]
        if changed:
            return Check("keys unique and stable", False,
                         f"{len(changed)} key(s) changed between two runs on "
                         f"the same file; keys must come from the file "
                         f"(an id column, or the row number), not from order "
                         f"of iteration or randomness",
                         sorted(changed)[:MAX_EXAMPLES])
    return Check("keys unique and stable", True, f"{len(keys)} unique keys"
                 + (", identical across two runs" if second_run is not None
                    else ""))


def _tokens(text: str) -> List[str]:
    return _TOKEN_RE.findall(text)


def _check_verbatim(items, index: _Index) -> Check:
    if index.kind not in ("workbook", "text"):
        return Check("placeholders and tags intact", True,
                     "structured file: compared with the built-in reader instead")
    stripped_cells = defaultdict(list)
    for cell in index.where:
        stripped_cells[_TOKEN_RE.sub("", cell).strip()].append(cell)
    broken, altered = [], []
    for key, text in items:
        if index.contains(text):
            continue
        candidates = stripped_cells.get(_TOKEN_RE.sub("", text).strip(), [])
        if candidates and _tokens(candidates[0]) != _tokens(text):
            broken.append((key, text, candidates[0]))
        else:
            altered.append((key, text))
    if broken:
        return Check("placeholders and tags intact", False,
                     f"{len(broken)} text(s) lost or changed placeholders or "
                     f"tags; copy cell text exactly",
                     [f"{k}: got {t[:50]!r}, the file has {c[:50]!r}"
                      for k, t, c in broken[:MAX_EXAMPLES]])
    if items and len(altered) / len(items) > VERBATIM_TOLERANCE:
        return Check("placeholders and tags intact", False,
                     f"{len(altered)} text(s) do not appear in the file "
                     f"verbatim (trimmed, joined or rewritten?)",
                     [f"{k}: {t[:60]!r}" for k, t in altered[:MAX_EXAMPLES]])
    return Check("placeholders and tags intact", True,
                 "texts match the file verbatim")


def _check_builtin(items, builtin) -> Check:
    if builtin is None:
        return Check("agrees with the built-in reader", True,
                     "no built-in reader for this layout")
    ours = {t for _k, t in items}
    theirs = {t for _k, t in _texts(builtin)}
    if not theirs:
        return Check("agrees with the built-in reader", True,
                     "the built-in reader found nothing to compare")
    missing = sorted(theirs - ours)
    extra = sorted(ours - theirs)
    overlap = len(ours & theirs) / max(1, len(ours | theirs))
    if overlap >= 0.95:
        return Check("agrees with the built-in reader", True,
                     f"{overlap:.0%} of texts agree")
    return Check("agrees with the built-in reader", False,
                 f"only {overlap:.0%} of texts agree with the built-in reader: "
                 f"{len(missing)} it found are missing, {len(extra)} are extra",
                 [f"missing: {t[:60]!r}" for t in missing[:3]]
                 + [f"extra: {t[:60]!r}" for t in extra[:3]])


def builtin_reading(path: Path, source_lang: Optional[str]) -> Optional[list]:
    """What the built-in reader gets from the file without help. For a
    workbook, every sheet it is confident about, even when another sheet
    (notes, a cover page) makes it refuse the whole file."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in sf.SUPPORTED:
        return None
    if suffix not in sf.TABULAR:
        try:
            return sf.read_source(path, source_lang=source_lang)
        except Exception:
            return None
    out: list = []
    for sheet, rows in sf.sheets_of(path).items():
        try:
            mapping, confidence, _why = sf.propose_mapping(
                rows, sheet=sheet, source_lang=source_lang)
            if confidence == "high":
                out.extend(sf.read_tabular(path, mapping))
        except Exception:
            continue
    return out or None


def check_extraction(records: Sequence[Any], *, path: Path,
                     source_lang: str, second_run: Optional[Sequence[Any]] = None,
                     builtin: Optional[Sequence[Any]] = None) -> CheckReport:
    """Every semantic check on one extraction from `path`."""
    items = _texts(records)
    index = _Index(path)
    return CheckReport([
        _check_script(items, index, source_lang),
        _check_headers_blank(items, index),
        _check_coverage(items, index),
        _check_keys(items, second_run),
        _check_verbatim(items, index),
        _check_builtin(items, builtin),
    ])
