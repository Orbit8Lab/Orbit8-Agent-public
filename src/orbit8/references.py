"""Reference files a client sends with a job: glossary, TM, style guide (#59).

Until now a job could only be given SOURCE files. A client's glossary,
translation memory and style guide entered only through the CLI or by
placing files in `40-reference/` by hand, so a web job with a perfectly
good client termbase ran its glossary stage from extraction alone.

Every reader here is deterministic — no model reads a reference file:

| kind     | formats                         | becomes                         |
|----------|---------------------------------|---------------------------------|
| glossary | .tbx, every source format, .zip| T1 terms, locked, in the staged |
|          |                                 | glossary a person reviews at G1 |
| tm       | every source format, .zip      | TM pairs: see tm_files.py (#142)|
| style    | .docx .pdf .md .txt .xlsx .csv  | stored as-is (analysis is #60)  |

Spreadsheets need to say which column is the source and which column
holds each target locale. That is proposed from the header names (the
same language vocabulary `source_formats` uses), and a person confirms it
when the proposal is unsure — exactly like a source file's column mapping.

Storage is per job, `jobs/<id>/references/<kind>/<file>`, with a manifest
beside it (never `job.json`, which the running pipeline rewrites). "Save
for this client" is an explicit act that copies a file into
`tenants/<tenant>/references/<kind>/`: tenant memory is curated, never
written automatically (memory.py).

## When each kind takes effect

- **Glossary** terms are merged into a locale's staged T1 when ASSET
  stages it, or right away when the staged glossary already exists, and
  in any case before G1 freezes it. Client terms win over extracted ones
  and carry `"locked": true` and `"source": "client glossary <file>"`, so
  they are visible — and still editable — at G1. Each file is merged into
  a locale ONCE; a person who then edits or removes a client term at G1
  is not overridden. After G1 the glossary is frozen and a glossary
  reference can no longer be added or removed (post-G1 changes are #74).
- **TM** files are earlier translations (#142, `tm_files.py`): read the
  way source files are (every source format, two single-language files
  paired by key, or a script the AI writes and a person confirms), each
  given a trust level (locked · reuse · post_edit · reference) and
  applied to the strings still to be translated, never over a locked
  glossary term. Their pairs also load into the job's TM, which ranks
  human > client > machine, as examples; exact reuse is `tm_files.apply`.
- **Style guides** are stored and listed only.
"""
from __future__ import annotations

import json
import re
import shutil
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import source_formats as sf
from .safe_names import safe_filename_part

KINDS = ("glossary", "tm", "style")
TABULAR = sf.TABULAR
SUFFIXES: Dict[str, set] = {
    # Read like source files (reference_reading.py, #143), plus TBX.
    "glossary": sf.SUPPORTED | {".tbx", ".zip"},
    # Read like source files (tm_files.py, #142): any format the source
    # intake reads, a .zip of them, or a script the AI writes for the rest.
    "tm": sf.SUPPORTED | {".zip"},
    "style": {".docx", ".pdf", ".md", ".txt", ".xlsx", ".xls", ".csv"},
}
#: A reference file larger than this is refused: a glossary or TM that
#: big is almost always the wrong file, and a style guide does not need it.
MAX_BYTES = 50 * 1024 * 1024
CLIENT_ORIGIN = "client"
SAMPLE = 5

REFERENCES_DIR = "references"
MANIFEST = "manifest.json"
_lock = threading.Lock()

_TYPE_NAMES = ("type", "category", "kind", "类型", "分类", "类别")
_NOTE_NAMES = ("note", "notes", "comment", "comments", "remark", "remarks",
               "description", "备注", "说明", "注释")
_STATUS_NAMES = ("status", "state", "usage", "状态", "用法", "状況", "상태")

#: What a glossary row's status says, first match wins (#143): forbidden
#: (this rendering must not appear), dnt (the term stays as written),
#: preferred (a suggestion), locked (approved).
ROW_STATUS = (
    ("forbidden", ("forbidden", "banned", "do not use", "don't use",
                   "dont use", "deprecated", "obsolete", "禁用", "禁止",
                   "弃用", "废弃", "不可用", "不要用", "使用禁止", "금지")),
    ("dnt", ("dnt", "do not translate", "don't translate", "dont translate",
             "untranslatable", "no translation", "keep as is", "keep",
             "不翻译", "不译", "勿译", "保留原文", "原文保留", "保留",
             "翻訳しない", "번역 안 함", "번역하지")),
    ("preferred", ("preferred", "suggested", "proposed", "draft",
                   "candidate", "推荐", "建议", "待定")),
    ("locked", ("approved", "locked", "final", "confirmed", "已确认",
                "确认", "批准", "定稿")),
)


def row_status(text: Optional[str]) -> Optional[str]:
    """forbidden · dnt · preferred · locked, from a status cell; None when
    the cell is empty or says nothing we know."""
    cell = (text or "").strip().lower()
    for words in CASE_WORDS:          # "keep case" is not "keep" (dnt)
        cell = cell.replace(words, " ")
    cell = cell.strip()
    if not cell:
        return None
    for status, words in ROW_STATUS:
        if any(w in cell for w in words):
            return status
    return None


#: Words in a status cell that force a term's capitalization (#166):
#: "Approved, exact case", "locked / case-sensitive", "确认 区分大小写".
CASE_WORDS = ("exact case", "case sensitive", "case-sensitive", "match case",
              "keep case", "force capitalization", "force capitalisation",
              "capitalized", "capitalised", "区分大小写", "大小写",
              "大文字小文字")


def row_case(text: Optional[str]) -> Optional[str]:
    """"exact" when a status cell asks for the term's capitalization to be
    kept exactly; None otherwise."""
    cell = (text or "").strip().lower()
    return "exact" if cell and any(w in cell for w in CASE_WORDS) else None


class ReferenceError(ValueError):
    """A reference file that cannot be used as given (the reason is for
    the person who uploaded it)."""


def guess_kind(suffix: str) -> Optional[str]:
    """The kind a suffix can only be. Spreadsheets could be any of the
    three, so the uploader must say."""
    suffix = suffix.lower()
    if suffix in (".tmx", ".po", ".xlf", ".xliff"):
        return "tm"                 # earlier translations (#142)
    if suffix == ".tbx":
        return "glossary"
    if suffix in (".docx", ".pdf", ".md", ".txt"):
        return "style"
    return None


# ------------------------------------------------------------ mapping

@dataclass
class TableMapping:
    """Which columns of a glossary/TM sheet are what. Columns are header
    names as `source_formats.headers_of` gives them."""
    sheet: Optional[str] = None
    header_row: int = 1
    source: Optional[str] = None
    #: target locale → column
    targets: Dict[str, str] = field(default_factory=dict)
    type: Optional[str] = None
    note: Optional[str] = None
    #: the string id column of a TM sheet, for matching by key (#142)
    key: Optional[str] = None
    #: a glossary row's status: approved, forbidden, do-not-translate (#143)
    status: Optional[str] = None

    @classmethod
    def from_dict(cls, data: dict) -> "TableMapping":
        return cls(sheet=data.get("sheet"),
                   header_row=int(data["header_row"]
                                  if data.get("header_row") is not None else 1),
                   source=data.get("source") or None,
                   targets={k: v for k, v in (data.get("targets") or {}).items()
                            if v},
                   type=data.get("type") or None,
                   note=data.get("note") or None,
                   key=data.get("key") or None,
                   status=data.get("status") or None)

    def to_dict(self) -> dict:
        return asdict(self)


def find_in(headers: List[str], norm: List[str], names) -> Optional[str]:
    return next((headers[i] for i, n in enumerate(norm) if n in names), None)


def _two_columns_by_script(rows, header_row: int, headers: List[str],
                           norm: List[str], source_lang: str, locale: str,
                           key: Optional[str]) -> Optional[Tuple[str, str]]:
    """A sheet of exactly two text columns whose writing systems are the
    source's and the one target language's: (source column, target column).
    Position alone is not enough: "term / definition" is two columns too."""
    from . import intake_checks as ic
    skip = {find_in(headers, norm, _TYPE_NAMES),
            find_in(headers, norm, _NOTE_NAMES), key}
    data = rows[header_row:header_row + 50]
    scripts: Dict[str, Optional[str]] = {}
    for i, h in enumerate(headers):
        if h in skip:
            continue
        found = [ic.script_of(r[i]) for r in data if i < len(r) and r[i].strip()]
        found = [f for f in found if f]
        if found:
            scripts[h] = max(set(found), key=found.count)
    if len(scripts) != 2 or len(set(scripts.values())) != 2:
        return None
    src = next((h for h, sc in scripts.items()
                if sc in ic._expected(source_lang)), None)
    tgt = next((h for h, sc in scripts.items()
                if h != src and sc in ic._expected(locale)), None)
    return (src, tgt) if src and tgt else None


def _role_header(row: List[str]) -> bool:
    """A first row naming roles or languages: "Term | Translation",
    "源语言 | 目标语言", "English Term | Chinese Term"."""
    cells = [sf._norm(c) for c in row if str(c).strip()]
    named = [c for c in cells if c in SOURCE_ROLE or c in TARGET_ROLE
             or header_language(c)]
    return len(cells) >= 2 and len(named) >= 2


def _lang_names(locale: str) -> Tuple[str, ...]:
    lang = locale.lower()
    names = (sf._LANG_NAMES.get(lang) or sf._LANG_NAMES.get(lang.replace("_", "-"))
             or ())
    base = sf._LANG_NAMES.get(lang.split("-")[0].split("_")[0], ())
    # zh-TW must not pick a plain "中文" column; plain locales take their base.
    if lang in ("zh-tw", "zh-hant", "zh_tw"):
        base = ()
    return tuple(dict.fromkeys((lang, *names, *base)))


#: Headers that name a column's ROLE, not its language (#143): clients'
#: glossaries and TMs are as often "Source / Target" or "原文 / 译文" as
#: "English / 中文".
SOURCE_ROLE = ("source", "source term", "source text", "source language",
               "original", "original text", "term", "terms", "原文", "源文",
               "源语言", "源文本", "术语", "词条")
TARGET_ROLE = ("target", "target term", "target text", "target language",
               "translation", "translations", "translated", "译文", "译名",
               "翻译", "目标语言", "目标文本")
_QUALIFIER = re.compile(r"[(（\[]([^)）\]]*)[)）\]]")
_ROLE_WORDS = re.compile(
    r"\b(terms?|translations?|text|language|name)\b|术语|译名|译文|翻译|文本|语言")
_SHORT = {"cn": "zh", "chs": "zh", "sc": "zh", "tw": "zh-tw", "hk": "zh-tw",
          "cht": "zh-tw", "tc": "zh-tw", "jp": "ja", "kr": "ko", "us": "en",
          "uk": "en", "gb": "en", "br": "pt"}


def header_language(header: str) -> Optional[str]:
    """The language a column header names, however it is decorated:
    "Chinese (Simplified)", "English Term", "简体中文译名", "CN", "zh_TW".
    A role word on its own ("原文", "Translation") names no language."""
    norm = sf._norm(header)
    if norm in SOURCE_ROLE or norm in TARGET_ROLE:
        return None
    qualifiers = " ".join(_QUALIFIER.findall(norm))
    if "traditional" in qualifiers or "繁" in norm:
        return "zh-tw"
    bare = _ROLE_WORDS.sub(" ", _QUALIFIER.sub(" ", norm))
    bare = re.sub(r"\s+", " ", bare).strip(" -_:")
    if not bare:
        return None
    if bare in _SHORT:
        return _SHORT[bare]
    for lang, names in sf._LANG_NAMES.items():
        if bare in names and bare != "原文":
            return lang
    if "simplified" in qualifiers and bare == "chinese":
        return "zh"
    return None


def _same_lang(lang: Optional[str], locale: str) -> bool:
    return bool(lang) and _matches(lang, locale)


def propose_table(rows: List[List[str]], *, sheet: Optional[str],
                  source_lang: str, locales: List[str]
                  ) -> Tuple[TableMapping, str, List[str]]:
    """(mapping, confidence high|low, reasons) for a glossary/TM sheet.

    A column is the source or a target by the language its header names,
    else by its role ("Source", "原文" / "Target", "译文"); with one target
    language, a sheet of just two text columns is source → target."""
    base, _conf, _why = sf.propose_mapping(rows, sheet=sheet,
                                           source_lang=source_lang)
    if base.header_row == 0 and rows and _role_header(rows[0]):
        base.header_row = 1          # "Term / Translation" is a header row
    headers = sf.headers_of(rows, base.header_row)
    norm = [sf._norm(h) for h in headers]
    langs = [header_language(h) for h in headers]
    reasons: List[str] = []
    source = next((headers[i] for i, lang in enumerate(langs)
                   if _same_lang(lang, source_lang)), None)
    if source is None:
        source = next((headers[i] for i, n in enumerate(norm)
                       if n in SOURCE_ROLE), None)
    targets: Dict[str, str] = {}
    for locale in locales:
        col = next((headers[i] for i, lang in enumerate(langs)
                    if _same_lang(lang, locale) and headers[i] != source
                    and headers[i] not in targets.values()), None)
        if col:
            targets[locale] = col
    missing = [loc for loc in locales if loc not in targets]
    role_targets = [headers[i] for i, n in enumerate(norm)
                    if n in TARGET_ROLE and headers[i] not in targets.values()]
    if len(missing) == 1 and len(role_targets) == 1:
        targets[missing[0]] = role_targets[0]
    if len(locales) == 1 and not targets:
        pair = _two_columns_by_script(rows, base.header_row, headers, norm,
                                      source_lang, locales[0], base.key)
        if pair:
            source, targets[locales[0]] = pair
    if source is None:
        source = base.source
        reasons.append(f"no column named for the source language "
                       f"({source_lang}) — guessed {source!r}")
    for locale in locales:
        if locale not in targets:
            reasons.append(f"no column named for {locale}")
    if not targets:
        reasons.append("pick the column for at least one target language")

    def find(names):
        return find_in(headers, norm, names)

    if base.header_row == 0:
        reasons.append("no header row found — columns are A, B, C…")
    key = base.key if base.key not in (source, *targets.values()) else None
    mapping = TableMapping(sheet=sheet, header_row=base.header_row,
                           source=source, targets=targets,
                           type=find(_TYPE_NAMES), note=find(_NOTE_NAMES),
                           key=key, status=find(_STATUS_NAMES))
    confidence = "high" if source and targets and not reasons else "low"
    return mapping, confidence, reasons


# ------------------------------------------------------------- readers

Pair = Dict[str, str]          # {source, target, type?, note?, status?}


def read_table(path: Path, mapping: TableMapping) -> Dict[str, List[Pair]]:
    """locale → rows, from a spreadsheet with a confirmed mapping."""
    sheets = sf.sheets_of(path)
    name = mapping.sheet if mapping.sheet in sheets else next(iter(sheets), None)
    if name is None:
        raise ReferenceError("the workbook has no sheets")
    rows = sheets[name]
    headers = sf.headers_of(rows, mapping.header_row)
    idx = {h: i for i, h in enumerate(headers)}
    if not mapping.source or mapping.source not in idx:
        raise ReferenceError(f"pick the source column (columns: "
                             f"{', '.join(headers)})")
    if not mapping.targets:
        raise ReferenceError("pick the column for at least one target language")
    for col in [*mapping.targets.values(), mapping.type, mapping.note,
                mapping.key, mapping.status]:
        if col and col not in idx:
            raise ReferenceError(f"no column {col!r} in {name}")

    def get(row, col):
        i = idx.get(col) if col else None
        return row[i].strip() if i is not None and i < len(row) else ""

    out: Dict[str, List[Pair]] = {loc: [] for loc in mapping.targets}
    for row in rows[mapping.header_row:]:
        source = get(row, mapping.source)
        if not source:
            continue
        status = get(row, mapping.status)
        for locale, col in mapping.targets.items():
            target = get(row, col)
            if not target and row_status(status) == "dnt":
                target = source          # kept as written
            if not target:
                continue
            pair = {"source": source, "target": target}
            if status:
                pair["status"] = status
            if get(row, mapping.key):
                pair["key"] = get(row, mapping.key)
            if get(row, mapping.type):
                pair["type"] = get(row, mapping.type)
            if get(row, mapping.note):
                pair["note"] = get(row, mapping.note)
            out[locale].append(pair)
    return out


def _lang_of(el) -> str:
    return (el.get("{http://www.w3.org/XML/1998/namespace}lang")
            or el.get("lang") or "").lower()


_TRADITIONAL = ("zh-tw", "zh-hk", "zh-mo", "zh-hant")


def _matches(lang: str, locale: str) -> bool:
    lang, locale = lang.lower().replace("_", "-"), locale.lower().replace("_", "-")
    if lang == locale:
        return True
    # Traditional and Simplified Chinese share the base tag `zh` but are
    # different targets: a zh-TW entry must not land in a zh (or zh-CN) job.
    if lang.startswith(_TRADITIONAL) != locale.startswith(_TRADITIONAL):
        return False
    # A regional variant on one side only: zh-CN ↔ zh, en ↔ en-US. Two
    # different regions (zh-CN vs zh-TW) are different languages here.
    if "-" in lang and "-" in locale:
        return False
    return lang.split("-")[0] == locale.split("-")[0]


def read_tmx_pairs(path: Path, *, source_lang: str, locales: List[str]
                   ) -> Dict[str, List[Pair]]:
    """locale → pairs, from every <tu> that has the source language and
    that locale."""
    try:
        root = sf._xml_root(path)
    except sf.FormatError as err:
        raise ReferenceError(str(err)) from None
    out: Dict[str, List[Pair]] = {loc: [] for loc in locales}
    for tu in (el for el in root.iter() if sf._local(el.tag) == "tu"):
        variants = {}
        for tuv in tu:
            if sf._local(tuv.tag) != "tuv":
                continue
            seg = next((s for s in tuv if sf._local(s.tag) == "seg"), None)
            variants[_lang_of(tuv)] = sf._text_of(seg)
        source = next((v for lang, v in variants.items()
                       if _matches(lang, source_lang)), "")
        if not source.strip():
            continue
        for locale in locales:
            target = next((v for lang, v in variants.items()
                           if _matches(lang, locale)), "")
            if target.strip():
                out[locale].append({"source": source, "target": target})
    return out


def read_tbx(path: Path, *, source_lang: str, locales: List[str]
             ) -> Dict[str, List[Pair]]:
    """locale → terms, from TBX (termEntry › langSet › tig|ntig › term)."""
    try:
        root = sf._xml_root(path)
    except sf.FormatError as err:
        raise ReferenceError(str(err)) from None
    out: Dict[str, List[Pair]] = {loc: [] for loc in locales}

    def terms_of(lang_set):
        return [sf._text_of(t).strip() for t in lang_set.iter()
                if sf._local(t.tag) == "term" and sf._text_of(t).strip()]

    def note_of(el):
        for child in el.iter():
            if sf._local(child.tag) in ("descrip", "note") and \
                    sf._text_of(child).strip():
                return sf._text_of(child).strip()
        return ""

    for entry in (el for el in root.iter() if sf._local(el.tag) == "termEntry"):
        sets = [ls for ls in entry if sf._local(ls.tag) == "langSet"]
        source_terms = next((terms_of(ls) for ls in sets
                             if _matches(_lang_of(ls), source_lang)), [])
        if not source_terms:
            continue
        note = note_of(entry)
        for locale in locales:
            target = next((terms_of(ls) for ls in sets
                           if _matches(_lang_of(ls), locale)), [])
            if target:
                pair = {"source": source_terms[0], "target": target[0]}
                if note:
                    pair["note"] = note
                out[locale].append(pair)
    return out


# ------------------------------------------------------------ the store

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class References:
    """One job's reference files and their manifest."""

    def __init__(self, job_dir: Path, *, source_lang: str,
                 locales: List[str]):
        self.dir = Path(job_dir) / REFERENCES_DIR
        self.source_lang = source_lang
        self.locales = list(locales)

    # -- manifest --------------------------------------------------------

    @property
    def manifest_path(self) -> Path:
        return self.dir / MANIFEST

    def entries(self) -> List[dict]:
        if not self.manifest_path.exists():
            return []
        try:
            return json.loads(self.manifest_path.read_text(encoding="utf-8")
                              ).get("files", [])
        except (OSError, json.JSONDecodeError):
            return []

    def _save(self, entries: List[dict]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.manifest_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"files": entries}, ensure_ascii=False,
                                  indent=2), encoding="utf-8")
        tmp.replace(self.manifest_path)

    def get(self, name: str) -> dict:
        for entry in self.entries():
            if entry["name"] == name:
                return entry
        raise KeyError(name)

    def path_of(self, entry: dict) -> Path:
        return self.dir / entry["kind"] / entry["file"]

    def _update(self, name: str, **changes) -> dict:
        with _lock:
            entries = self.entries()
            for entry in entries:
                if entry["name"] == name:
                    entry.update(changes)
                    self._save(entries)
                    return entry
        raise KeyError(name)

    # -- add / remove ----------------------------------------------------

    def folder(self, kind: str) -> Path:
        if kind not in KINDS:
            raise ReferenceError(f"kind must be one of {', '.join(KINDS)}")
        return self.dir / kind

    def check(self, path: Path, kind: Optional[str]) -> str:
        """The kind this saved file is, or ReferenceError (the file is
        removed by the caller)."""
        suffix = path.suffix.lower()
        kind = kind or guess_kind(suffix)
        if kind is None:
            raise ReferenceError(
                f"{path.name}: say whether this is a glossary, a TM or a "
                f"style guide")
        if kind not in KINDS:
            raise ReferenceError(f"kind must be one of {', '.join(KINDS)}")
        if suffix not in SUFFIXES[kind]:
            raise ReferenceError(
                f"{path.name}: a {kind} must be one of "
                f"{', '.join(sorted(SUFFIXES[kind]))}")
        if path.stat().st_size > MAX_BYTES:
            raise ReferenceError(
                f"{path.name} is larger than {MAX_BYTES // (1024 * 1024)} MB")
        return kind

    def add(self, path: Path, kind: str, *, by: Optional[str],
            origin: Optional[str] = None) -> dict:
        """Register a file already saved under `folder(kind)`."""
        with _lock:
            entries = self.entries()
            name = f"{kind}/{path.name}"
            entries = [e for e in entries if e["name"] != name]
            entry = {"name": name, "kind": kind, "file": path.name,
                     "added_by": by, "added_at": _now(), "mapping": None,
                     "applied": [], "saved_to_client": False}
            if origin:
                entry["from_library"] = origin
            entries.append(entry)
            self._save(entries)
        return entry

    def remove(self, name: str) -> dict:
        with _lock:
            entries = self.entries()
            entry = next((e for e in entries if e["name"] == name), None)
            if entry is None:
                raise KeyError(name)
            self._save([e for e in entries if e["name"] != name])
        self.path_of(entry).unlink(missing_ok=True)
        return entry

    def set_mapping(self, name: str, mapping: Optional[dict]) -> dict:
        entry = self.get(name)
        if Path(entry["file"]).suffix.lower() not in TABULAR \
                or entry["kind"] == "style":
            raise ReferenceError("only glossary/TM spreadsheets take a "
                                 "column mapping")
        value = TableMapping.from_dict(mapping).to_dict() if mapping else None
        return self._update(name, mapping=value)

    def mark_applied(self, name: str, locales: List[str]) -> None:
        entry = self.get(name)
        self._update(name, applied=sorted(set(entry.get("applied") or [])
                                          | set(locales)))

    # -- reading ---------------------------------------------------------

    def _table_mapping(self, entry: dict, rows_by_sheet) -> Tuple[
            TableMapping, str, List[str]]:
        if entry.get("mapping"):
            return TableMapping.from_dict(entry["mapping"]), "confirmed", []
        sheet = next(iter(rows_by_sheet), None)
        return propose_table(rows_by_sheet.get(sheet, []), sheet=sheet,
                             source_lang=self.source_lang, locales=self.locales)

    def pairs(self, entry: dict) -> Dict[str, List[Pair]]:
        """locale → pairs of a glossary or TM file, or ReferenceError."""
        path = self.path_of(entry)
        suffix = path.suffix.lower()
        if suffix == ".tmx":
            return read_tmx_pairs(path, source_lang=self.source_lang,
                                  locales=self.locales)
        if suffix == ".tbx":
            return read_tbx(path, source_lang=self.source_lang,
                            locales=self.locales)
        try:
            sheets = sf.sheets_of(path)
        except sf.FormatError as err:
            raise ReferenceError(str(err)) from None
        mapping, confidence, reasons = self._table_mapping(entry, sheets)
        if confidence == "low":
            raise ReferenceError("needs_mapping: " + "; ".join(reasons))
        try:
            return read_table(path, mapping)
        except sf.FormatError as err:
            raise ReferenceError(str(err)) from None

    def describe(self, entry: dict) -> dict:
        """What was understood: status, counts per locale, language pair,
        a sample — and for spreadsheets the sheets, headers, preview and
        proposed mapping so a person can confirm the columns."""
        path = self.path_of(entry)
        out = {**entry, "size": path.stat().st_size if path.exists() else 0,
               "format": path.suffix.lower().lstrip("."),
               "source_lang": self.source_lang}
        if entry["kind"] == "style":
            return {**out, "status": "stored", "counts": {}}
        if path.suffix.lower() in TABULAR:
            try:
                sheets = sf.sheets_of(path)
            except sf.FormatError as err:
                return {**out, "status": "error", "error": str(err),
                        "counts": {}}
            mapping, confidence, reasons = self._table_mapping(entry, sheets)
            sheet = mapping.sheet if mapping.sheet in sheets else next(
                iter(sheets), None)
            rows = sheets.get(sheet, [])
            out.update(sheets=list(sheets), proposed=mapping.to_dict(),
                       confidence=confidence, reasons=reasons,
                       headers=sf.headers_of(rows, mapping.header_row),
                       preview=rows[:sf.PREVIEW_ROWS],
                       # every sheet, so a person can pick another one
                       previews={n: r[:sf.PREVIEW_ROWS]
                                 for n, r in sheets.items()})
        try:
            pairs = self.pairs(entry)
        except ReferenceError as err:
            message = str(err)
            if message.startswith("needs_mapping: "):
                return {**out, "status": "needs_mapping",
                        "error": message.split(": ", 1)[1], "counts": {}}
            return {**out, "status": "error", "error": message, "counts": {}}
        counts = {loc: len(rows) for loc, rows in pairs.items()}
        sample = next((rows[:SAMPLE] for rows in pairs.values() if rows), [])
        status = "ok" if any(counts.values()) else "empty"
        return {**out, "status": status, "counts": counts,
                "pairs": [f"{self.source_lang}→{loc}" for loc, n in
                          counts.items() if n],
                "sample": sample}

    # -- what the pipeline uses -----------------------------------------

    def glossary_terms(self, locale: str) -> Dict[str, Tuple[str, dict]]:
        """term → (reference name, T1 entry) for one locale, from every
        usable glossary file however it was read (glossary_files.py, #143).
        A file used as `preferred` gives unlocked terms. Where two files
        disagree the newer one's is staged, and the clash is reported
        (`glossary_files.conflicts`)."""
        from .glossary_files import terms
        out: Dict[str, Tuple[str, dict]] = {}
        for source, found in terms(self, locale).items():
            last = found[-1]
            term = {"translation": last["translation"],
                    "type": last.get("type") or "other", "tier": 1,
                    "locked": last["locked"],
                    "source": client_tag(last["file"])}
            if last.get("note"):
                term["sense_note"] = last["note"]
            if last.get("dnt"):
                term["dnt"] = True       # kept as written (#143)
            if last.get("case"):
                term["case"] = last["case"]       # forced (#166)
            out[source] = (last["name"], term)
        return out

    def tm_pairs(self) -> Dict[str, List[Pair]]:
        out: Dict[str, List[Pair]] = {loc: [] for loc in self.locales}
        for entry in self.entries():
            if entry["kind"] != "tm":
                continue
            try:
                for loc, rows in self.pairs(entry).items():
                    out.setdefault(loc, []).extend(rows)
            except ReferenceError:
                continue
        return out


def client_tag(file: str) -> str:
    return f"client glossary {file}"


def merge_terms(t1: Dict[str, dict], refs: References, locale: str, *,
                only_new: bool = True) -> Tuple[Dict[str, dict], List[str]]:
    """(t1 with client terms merged, reference names merged). With
    `only_new`, a file already merged into this locale is skipped, so a
    person's later edit at G1 is never overridden."""
    applied = {e["name"]: set(e.get("applied") or []) for e in refs.entries()}
    merged = dict(t1)
    names: set = set()
    for term, (name, entry) in refs.glossary_terms(locale).items():
        if only_new and locale in applied.get(name, set()):
            continue
        # A client's term wins over the same word extracted in another
        # capitalization ("Rift" over a proposed "rift"); two client files
        # that disagree are settled by `glossary.merge_case_variants`.
        for other in [k for k in merged if k != term
                      and k.lower() == term.lower()
                      and not str(merged[k].get("source", "")).startswith(
                          "client glossary ")]:
            del merged[other]
        merged[term] = entry
        names.add(name)
    return merged, sorted(names)


def drop_terms_from(t1: Dict[str, dict], file: str) -> Dict[str, dict]:
    """t1 without the terms a client file put there (still tagged)."""
    tag = client_tag(file)
    return {k: v for k, v in t1.items() if v.get("source") != tag}


def load_tm(refs: References, tm) -> int:
    """Replace the job's `client` TM pairs with those of the current TM
    references. Returns how many pairs were loaded."""
    tm.clear_origin(CLIENT_ORIGIN)
    n = 0
    for locale, rows in refs.tm_pairs().items():
        for row in rows:
            tm.store(row["source"], row["target"], locale, origin=CLIENT_ORIGIN)
            n += 1
    return n


# ------------------------------------------------------- client library

def library_dir(jobs_root: Path, tenant_id: str) -> Path:
    tenant = safe_filename_part(tenant_id, fallback="default")
    return Path(jobs_root) / "tenants" / tenant / REFERENCES_DIR


def library(jobs_root: Path, tenant_id: str) -> List[dict]:
    """Files saved for this client, by kind."""
    root = library_dir(jobs_root, tenant_id)
    out = []
    for kind in KINDS:
        folder = root / kind
        if not folder.exists():
            continue
        for path in sorted(folder.iterdir()):
            if path.is_file() and not path.name.endswith(_SIDECARS):
                out.append({"name": f"{kind}/{path.name}", "kind": kind,
                            "file": path.name, "size": path.stat().st_size})
    return out


#: Files beside a library file that say how to use it, not files of
#: their own: its column mapping, and a TM's trust level and language.
_SIDECARS = (".mapping.json", ".tm.json")
_TM_SETTINGS = ("trust", "lang")


def save_to_library(refs: References, name: str, jobs_root: Path,
                    tenant_id: str) -> dict:
    entry = refs.get(name)
    folder = library_dir(jobs_root, tenant_id) / entry["kind"]
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(refs.path_of(entry), folder / entry["file"])
    sidecar = folder / f"{entry['file']}.mapping.json"
    if entry.get("mapping"):
        sidecar.write_text(json.dumps(entry["mapping"], ensure_ascii=False),
                           encoding="utf-8")
    else:
        sidecar.unlink(missing_ok=True)
    settings = folder / f"{entry['file']}.tm.json"
    kept = {k: entry[k] for k in _TM_SETTINGS if entry.get(k)}
    if entry["kind"] == "tm" and kept:
        settings.write_text(json.dumps(kept, ensure_ascii=False),
                            encoding="utf-8")
    else:
        settings.unlink(missing_ok=True)
    return refs._update(name, saved_to_client=True)


def copy_from_library(refs: References, name: str, jobs_root: Path,
                      tenant_id: str, *, by: Optional[str]) -> dict:
    kind, _, file = name.partition("/")
    if kind not in KINDS or not file or safe_filename_part(file) != file:
        raise ReferenceError(f"{name!r} is not in this client's library")
    source = library_dir(jobs_root, tenant_id) / kind / file
    if not source.is_file():
        raise ReferenceError(f"{name!r} is not in this client's library")
    folder = refs.folder(kind)
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, folder / file)
    entry = refs.add(folder / file, kind, by=by, origin=name)
    sidecar = source.with_name(f"{file}.mapping.json")
    if sidecar.exists():
        entry = refs._update(entry["name"], mapping=json.loads(
            sidecar.read_text(encoding="utf-8")))
    settings = source.with_name(f"{file}.tm.json")
    if kind == "tm" and settings.exists():
        kept = json.loads(settings.read_text(encoding="utf-8"))
        entry = refs._update(entry["name"], **{
            k: v for k, v in kept.items() if k in _TM_SETTINGS})
    return entry
