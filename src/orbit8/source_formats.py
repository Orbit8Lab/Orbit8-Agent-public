"""Source-file readers for every format a client sends (ingest, stage 1).

Two families:

* **Structured** formats carry their own keys, so they read without help:
  .json (flat or nested → dotted keys), .po/.pot, .xlf/.xliff (1.2 and
  2.x), .tmx, iOS .strings, Android strings.xml, .resx, .yml/.yaml,
  .properties, .ini.
* **Tabular** formats (.xlsx/.xlsm/.xls, .csv/.tsv) need a *mapping*:
  which sheet, which header row, which column is the key, the source
  text, the context. `inspect` proposes one from the headers; a confident
  proposal is used as-is, an unsure one is marked `needs_mapping` so a
  person picks the columns instead of the job failing.

Everything returns `SourceString` records (key, text, context, max_len,
file_ref). Deterministic — no model is involved; formats outside this list
still go to the Adapter-Writer (codegen.py).
"""
from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from .schemas import SourceString

TABULAR = {".xlsx", ".xlsm", ".xls", ".csv", ".tsv"}
STRUCTURED = {".json", ".po", ".pot", ".xlf", ".xliff", ".tmx", ".strings",
              ".xml", ".resx", ".yml", ".yaml", ".properties", ".ini"}
SUPPORTED = TABULAR | STRUCTURED
#: How many data rows a preview shows.
PREVIEW_ROWS = 8


class FormatError(ValueError):
    """The file cannot be read as the format its name says."""


# ------------------------------------------------------------------ text

def read_text(path: Path) -> str:
    """Decode with the encodings localization exports actually use."""
    raw = Path(path).read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    for encoding in ("utf-8-sig", "gb18030", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise FormatError("cannot decode the file (not UTF-8/16, GB18030 or "
                      "Windows-1252)")


def _xml_root(path: Path):
    from defusedxml import ElementTree
    try:
        return ElementTree.fromstring(Path(path).read_bytes())
    except Exception as err:                            # noqa: BLE001
        raise FormatError(f"not well-formed XML: {err}") from None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text_of(el) -> str:
    """All text inside an element, inline tags kept as written."""
    if el is None:
        return ""
    from xml.etree.ElementTree import tostring
    inner = (el.text or "") + "".join(
        tostring(child, encoding="unicode") for child in el)
    # Inline tags must come back exactly as written (<g id="1">), not with
    # the ns0: prefixes and xmlns declarations ElementTree adds.
    inner = re.sub(r'\sxmlns(:\w+)?="[^"]*"', "", inner)
    return re.sub(r"<(/?)ns\d+:", r"<\1", inner)


# ------------------------------------------------------------ structured

def _flatten(value, prefix: str, out: List[Tuple[str, str]]) -> None:
    if isinstance(value, str):
        out.append((prefix, value))
    elif isinstance(value, dict):
        for k, v in value.items():
            _flatten(v, f"{prefix}.{k}" if prefix else str(k), out)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _flatten(v, f"{prefix}[{i}]", out)
    # numbers / booleans / null are not translatable text


def read_json(path: Path) -> List[SourceString]:
    try:
        data = json.loads(read_text(path))
    except ValueError as err:
        raise FormatError(f"not valid JSON: {err}") from None
    pairs: List[Tuple[str, str]] = []
    _flatten(data, "", pairs)
    return [SourceString(key=k or "root", text=v, file_ref=str(path))
            for k, v in pairs if v.strip()]


def read_yaml(path: Path) -> List[SourceString]:
    import yaml
    try:
        data = yaml.safe_load(read_text(path))
    except yaml.YAMLError as err:
        raise FormatError(f"not valid YAML: {err}") from None
    pairs: List[Tuple[str, str]] = []
    _flatten(data, "", pairs)
    return [SourceString(key=k, text=v, file_ref=str(path))
            for k, v in pairs if v.strip()]


def read_po(path: Path) -> List[SourceString]:
    from .ingest import ingest_po
    return ingest_po(Path(path))


def read_xliff(path: Path) -> List[SourceString]:
    """XLIFF 1.2 (<trans-unit><source>) and 2.x (<unit><segment><source>).
    Notes become context."""
    root = _xml_root(path)
    out: List[SourceString] = []
    for unit in root.iter():
        name = _local(unit.tag)
        if name not in ("trans-unit", "unit"):
            continue
        uid = unit.get("id") or unit.get("resname") or f"unit{len(out) + 1}"
        notes = [_text_of(n).strip() for n in unit.iter()
                 if _local(n.tag) == "note" and _text_of(n).strip()]
        if name == "trans-unit":
            sources = [s for s in unit if _local(s.tag) == "source"]
        else:
            sources = [s for seg in unit if _local(seg.tag) == "segment"
                       for s in seg if _local(s.tag) == "source"]
        text = "".join(_text_of(s) for s in sources)
        if text.strip():
            limit = unit.get("maxwidth") or unit.get("size-restriction")
            out.append(SourceString(
                key=uid, text=text, context="; ".join(notes) or None,
                max_len=int(limit) if (limit or "").isdigit() else None,
                file_ref=str(path)))
    if not out and root is not None and _local(root.tag) != "xliff":
        raise FormatError("not an XLIFF file")
    return out


def read_tmx(path: Path, source_lang: Optional[str] = None
             ) -> List[SourceString]:
    """Each <tu>'s variant in the source language (or the header's
    srclang, or the first one)."""
    root = _xml_root(path)
    header = next((el for el in root.iter() if _local(el.tag) == "header"), None)
    want = (source_lang or (header.get("srclang") if header is not None
                            else "") or "").lower()
    out: List[SourceString] = []
    for n, tu in enumerate((el for el in root.iter() if _local(el.tag) == "tu"),
                           start=1):
        variants = {}
        for tuv in tu:
            if _local(tuv.tag) != "tuv":
                continue
            lang = (tuv.get("{http://www.w3.org/XML/1998/namespace}lang")
                    or tuv.get("lang") or "").lower()
            seg = next((s for s in tuv if _local(s.tag) == "seg"), None)
            variants[lang] = _text_of(seg)
        if not variants:
            continue
        text = next((v for lang, v in variants.items()
                     if want and (lang == want or lang.split("-")[0] == want.split("-")[0])),
                    next(iter(variants.values())))
        if text.strip():
            out.append(SourceString(key=tu.get("tuid") or f"tu{n:05d}",
                                    text=text, file_ref=str(path)))
    return out


_STRINGS_RE = re.compile(
    r'(?:/\*(?P<comment>.*?)\*/\s*)?"(?P<key>(?:[^"\\]|\\.)*)"\s*=\s*'
    r'"(?P<value>(?:[^"\\]|\\.)*)"\s*;', re.S)


def _unescape_c(text: str) -> str:
    return (text.replace('\\"', '"').replace("\\n", "\n")
            .replace("\\t", "\t").replace("\\\\", "\\"))


def read_strings(path: Path) -> List[SourceString]:
    """iOS / macOS Localizable.strings: "key" = "value"; with /* comments */."""
    text = read_text(path)
    out = [SourceString(key=_unescape_c(m["key"]), text=_unescape_c(m["value"]),
                        context=(m["comment"] or "").strip() or None,
                        file_ref=str(path))
           for m in _STRINGS_RE.finditer(text)]
    if not out and text.strip():
        raise FormatError('no "key" = "value"; entries found')
    return out


def _android_text(el) -> str:
    text = _text_of(el)
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1]
    return (text.replace("\\'", "'").replace('\\"', '"')
            .replace("\\n", "\n").replace("\\t", "\t"))


def read_android_xml(path: Path) -> List[SourceString]:
    """Android res/values/strings.xml: <string>, <string-array>, <plurals>.
    translatable="false" entries are skipped."""
    root = _xml_root(path)
    if _local(root.tag) != "resources":
        raise FormatError("not an Android <resources> file")
    out: List[SourceString] = []
    for el in root:
        tag, name = _local(el.tag), el.get("name")
        if not name or el.get("translatable") == "false":
            continue
        if tag == "string":
            out.append(SourceString(key=name, text=_android_text(el),
                                    file_ref=str(path)))
        elif tag == "string-array":
            for i, item in enumerate(c for c in el if _local(c.tag) == "item"):
                out.append(SourceString(key=f"{name}[{i}]",
                                        text=_android_text(item),
                                        file_ref=str(path)))
        elif tag == "plurals":
            for item in el:
                if _local(item.tag) == "item":
                    out.append(SourceString(
                        key=f"{name}#{item.get('quantity', 'other')}",
                        text=_android_text(item), file_ref=str(path)))
    return [s for s in out if s.text.strip()]


def read_resx(path: Path) -> List[SourceString]:
    """.NET .resx: <data name><value/><comment/></data> (string resources
    only — entries with a type= are binary/other resources)."""
    root = _xml_root(path)
    out: List[SourceString] = []
    for data in root:
        if _local(data.tag) != "data" or data.get("type") or data.get("mimetype"):
            continue
        value = next((c for c in data if _local(c.tag) == "value"), None)
        comment = next((c for c in data if _local(c.tag) == "comment"), None)
        if value is not None and (value.text or "").strip():
            out.append(SourceString(
                key=data.get("name") or f"data{len(out) + 1}",
                text=value.text,
                context=(comment.text or "").strip() or None if comment is not None else None,
                file_ref=str(path)))
    return out


def read_properties(path: Path) -> List[SourceString]:
    """Java .properties and INI files (sections prefix the key)."""
    out: List[SourceString] = []
    section = ""
    pending_comment: List[str] = []
    lines = read_text(path).splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line:
            pending_comment = []
            continue
        if line[0] in "#!;":
            pending_comment.append(line[1:].strip())
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        while line.endswith("\\") and i < len(lines):     # continuation
            line = line[:-1] + lines[i].strip()
            i += 1
        m = re.match(r"^((?:[^=:\s\\]|\\.)+)\s*[=:]\s*(.*)$", line)
        if not m:
            continue
        key = m.group(1).replace("\\ ", " ")
        value = m.group(2).replace("\\n", "\n").replace("\\t", "\t")
        if value.strip():
            out.append(SourceString(
                key=f"{section}.{key}" if section else key, text=value,
                context=" ".join(pending_comment) or None, file_ref=str(path)))
        pending_comment = []
    return out


def read_xml(path: Path) -> List[SourceString]:
    root = _xml_root(path)
    name = _local(root.tag)
    if name == "resources":
        return read_android_xml(path)
    if name == "xliff":
        return read_xliff(path)
    if name == "tmx":
        return read_tmx(path)
    if name == "root":
        return read_resx(path)
    raise FormatError(f"unknown XML layout <{name}>; expected Android "
                      f"<resources>, XLIFF or TMX")


# ---------------------------------------------------------------- tabular

@dataclass
class Mapping:
    """Which parts of a sheet / CSV are what. Columns are header names
    (or 'Column C' when the header cell is empty); None = not present.
    `sheet` "*" = every sheet that has the source column (a workbook whose
    sheets share one layout)."""
    sheet: Optional[str] = None
    header_row: int = 1                    # 1-based; 0 = no header row
    key: Optional[str] = None              # None → row-based keys
    source: Optional[str] = None
    context: List[str] = field(default_factory=list)
    max_len: Optional[str] = None

    @classmethod
    def from_dict(cls, data: dict) -> "Mapping":
        return cls(sheet=data.get("sheet"),
                   header_row=int(data["header_row"]
                                  if data.get("header_row") is not None else 1),
                   key=data.get("key") or None,
                   source=data.get("source") or None,
                   context=[c for c in (data.get("context") or []) if c],
                   max_len=data.get("max_len") or None)

    def to_dict(self) -> dict:
        return asdict(self)


def _rows_csv(path: Path) -> Dict[str, List[List[str]]]:
    text = read_text(path)
    if Path(path).suffix.lower() == ".tsv":
        dialect = csv.excel_tab
    else:
        try:
            dialect = csv.Sniffer().sniff(text[:20000], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
    rows = [list(r) for r in csv.reader(io.StringIO(text), dialect)]
    return {Path(path).name: rows}


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _rows_xlsx(path: Path) -> Dict[str, List[List[str]]]:
    from openpyxl import load_workbook
    try:
        wb = load_workbook(Path(path), read_only=True, data_only=True)
    except Exception as err:                            # noqa: BLE001
        raise FormatError(f"not a readable Excel file: {err}") from None
    out = {}
    for ws in wb.worksheets:
        out[ws.title] = [[_cell(v) for v in row]
                         for row in ws.iter_rows(values_only=True)]
    wb.close()
    return out


def _rows_xls(path: Path) -> Dict[str, List[List[str]]]:
    import xlrd
    try:
        book = xlrd.open_workbook(str(path))
    except Exception as err:                            # noqa: BLE001
        raise FormatError(f"not a readable .xls file: {err}") from None
    return {sheet.name: [[_cell(sheet.cell_value(r, c))
                          for c in range(sheet.ncols)]
                         for r in range(sheet.nrows)]
            for sheet in book.sheets()}


def sheets_of(path: Path) -> Dict[str, List[List[str]]]:
    suffix = Path(path).suffix.lower()
    if suffix in (".csv", ".tsv"):
        return _rows_csv(path)
    if suffix == ".xls":
        return _rows_xls(path)
    return _rows_xlsx(path)


def _col_letter(i: int) -> str:
    out = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        out = chr(65 + r) + out
    return out


def headers_of(rows: List[List[str]], header_row: int) -> List[str]:
    """Column names from the header row; an empty or repeated header
    becomes 'Column C' so every column has a unique name."""
    width = max((len(r) for r in rows), default=0)
    raw = rows[header_row - 1] if 0 < header_row <= len(rows) else []
    names, seen = [], set()
    for i in range(width):
        name = (raw[i] if i < len(raw) else "").strip() or f"Column {_col_letter(i)}"
        if name in seen:
            name = f"{name} ({_col_letter(i)})"
        seen.add(name)
        names.append(name)
    return names


_KEY_NAMES = ("key", "id", "stringid", "string id", "string_id", "textid",
              "text id", "text_id", "msgctxt", "identifier", "name",
              "loc id", "locid", "string key", "键", "编号", "文本id", "id号")
_CONTEXT_NAMES = ("context", "comment", "comments", "note", "notes",
                  "description", "desc", "location", "speaker", "character",
                  "说明", "备注", "注释", "上下文", "位置", "角色")
_MAXLEN_NAMES = ("max length", "max_len", "maxlen", "max_length",
                 "char limit", "character limit", "limit", "长度限制", "字数限制")
_LANG_NAMES = {
    "en": ("en", "en-us", "en_us", "english", "英文", "英语"),
    "zh": ("zh", "zh-cn", "zh_cn", "zh-hans", "chinese", "simplified chinese",
           "中文", "简体中文", "简中", "原文"),
    "zh-tw": ("zh-tw", "zh_tw", "zh-hant", "traditional chinese", "繁体中文",
              "繁體中文", "繁中"),
    "ja": ("ja", "jp", "japanese", "日本語", "日文", "日语"),
    "ko": ("ko", "kr", "korean", "한국어", "韩文", "韩语"),
    "fr": ("fr", "french", "français", "法语"),
    "de": ("de", "german", "deutsch", "德语"),
    "es": ("es", "spanish", "español", "西班牙语"),
    "ru": ("ru", "russian", "русский", "俄语"),
    "pt": ("pt", "pt-br", "portuguese", "português", "葡萄牙语"),
}
_SOURCE_NAMES = ("source", "source text", "source_text", "sourcetext",
                 "original", "original text", "text", "string", "value",
                 "源文", "原文", "源文本")


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", name.strip().lower())


def _looks_like_header(rows: List[List[str]]) -> bool:
    """A first row of short, distinct, non-numeric labels over clearly
    longer data, in a file with more than one column."""
    first = [c.strip() for c in rows[0]] if rows else []
    data = [r for r in rows[1:20] if any(c.strip() for c in r)]
    filled = [c for c in first if c]
    if len(filled) < 2 or not data or len(set(filled)) != len(filled):
        return False
    if any(re.fullmatch(r"[\d.,\-]+", c) for c in filled):
        return False
    head = sum(len(c) for c in filled)
    body = sum(sum(len(c.strip()) for c in r) for r in data) / len(data)
    return head < 0.7 * body


def propose_mapping(rows: List[List[str]], *, sheet: Optional[str],
                    source_lang: Optional[str]) -> Tuple[Mapping, str, List[str]]:
    """(mapping, confidence high|low, reasons) for one sheet."""
    best_row, best_score = 0, 0
    for r in range(1, min(len(rows), 10) + 1):      # header in the top 10 rows
        names = [_norm(c) for c in rows[r - 1]]
        score = sum(1 for n in names if n in _KEY_NAMES or n in _SOURCE_NAMES
                    or n in _CONTEXT_NAMES or any(n in v for v in _LANG_NAMES.values()))
        if score > best_score:
            best_row, best_score = r, score
    if best_row == 0 and _looks_like_header(rows):
        best_row = 1
    # best_row 0: nothing looks like a header — every row is data.
    headers = headers_of(rows, best_row)
    data = rows[best_row:]
    norm = [_norm(h) for h in headers]
    reasons: List[str] = []

    def find(names) -> Optional[str]:
        return next((headers[i] for i, n in enumerate(norm) if n in names), None)

    lang = (source_lang or "").lower()
    lang_names = _LANG_NAMES.get(lang) or _LANG_NAMES.get(lang.split("-")[0]) or (lang,)
    source = find(lang_names) or find(_SOURCE_NAMES)
    key = find(_KEY_NAMES)
    context = [headers[i] for i, n in enumerate(norm) if n in _CONTEXT_NAMES]
    max_len = find(_MAXLEN_NAMES)

    def column(name):
        i = headers.index(name)
        return [r[i] if i < len(r) else "" for r in data]

    filled = [h for h in headers if any(v.strip() for v in column(h))]
    if source is None and filled:
        # the column with the longest text is most likely the source
        source = max((h for h in filled if h != key),
                     key=lambda h: sum(len(v) for v in column(h)), default=None)
        reasons.append(f"no column named like the {source_lang or 'source'} "
                       f"text — guessed {source!r}")
    if key is None:
        for h in filled:
            values = [v for v in column(h) if v.strip()]
            if h != source and values and len(set(values)) == len(values) and \
                    all(len(v) < 80 for v in values):
                key = h
                reasons.append(f"no key column header — guessed {key!r}")
                break
        else:
            reasons.append("no key column — rows will be keyed by row number")
    if key is not None:
        keys = [v for v in column(key) if v.strip()]
        if len(set(keys)) != len(keys):
            reasons.append(f"{key!r} has duplicate values")
    if best_row == 0:
        reasons.append("no header row found — columns are A, B, C…")
    mapping = Mapping(sheet=sheet, header_row=best_row, key=key, source=source,
                      context=context, max_len=max_len)
    confidence = "high" if not reasons and source else "low"
    return mapping, confidence, reasons


def read_tabular(path: Path, mapping: Mapping) -> List[SourceString]:
    sheets = sheets_of(path)
    name = mapping.sheet if mapping.sheet in sheets else next(iter(sheets), None)
    if name is None:
        raise FormatError("the workbook has no sheets")
    rows = sheets[name]
    headers = headers_of(rows, mapping.header_row)
    if not mapping.source or mapping.source not in headers:
        raise FormatError(f"pick the source text column (columns: "
                          f"{', '.join(headers)})")
    idx = {h: i for i, h in enumerate(headers)}
    for col in [mapping.key, mapping.max_len, *mapping.context]:
        if col and col not in idx:
            raise FormatError(f"no column {col!r} in {name}")

    def get(row, col):
        i = idx.get(col) if col else None
        return row[i] if i is not None and i < len(row) else ""

    out: List[SourceString] = []
    seen: Dict[str, Tuple[int, str]] = {}
    multi_sheet = len(sheets) > 1
    for n, row in enumerate(rows[mapping.header_row:],
                            start=mapping.header_row + 1):
        text = get(row, mapping.source)
        if not text.strip():
            continue
        key = get(row, mapping.key).strip() if mapping.key else ""
        if not key:
            key = f"{name}:ROW_{n:05d}" if multi_sheet else f"ROW_{n:05d}"
        if key in seen:
            if seen[key][1] == text:
                continue                         # the same row twice
            raise FormatError(f"key {key!r} is on rows {seen[key][0]} and {n} "
                              f"with different text — pick a key column with "
                              f"unique values, or none")
        seen[key] = (n, text)
        context = "; ".join(f"{c}: {get(row, c)}" for c in mapping.context
                            if get(row, c).strip()) or None
        limit = get(row, mapping.max_len).strip()
        out.append(SourceString(key=key, text=text, context=context,
                                max_len=int(limit) if limit.isdigit() else None,
                                file_ref=str(path)))
    return out


# ------------------------------------------------------------ entry points

def read_structured(path: Path, *, source_lang: Optional[str] = None
                    ) -> List[SourceString]:
    suffix = Path(path).suffix.lower()
    if suffix == ".json":
        return read_json(path)
    if suffix in (".po", ".pot"):
        return read_po(path)
    if suffix in (".xlf", ".xliff"):
        return read_xliff(path)
    if suffix == ".tmx":
        return read_tmx(path, source_lang)
    if suffix == ".strings":
        return read_strings(path)
    if suffix == ".xml":
        return read_xml(path)
    if suffix == ".resx":
        return read_resx(path)
    if suffix in (".yml", ".yaml"):
        return read_yaml(path)
    if suffix in (".properties", ".ini"):
        return read_properties(path)
    raise FormatError(f"unsupported format {suffix!r}")


def read_source(path: Path, *, mapping: Optional[dict] = None,
                source_lang: Optional[str] = None) -> List[SourceString]:
    """Records of one source file. A tabular file uses `mapping`, or its
    proposed mapping when that is confident; otherwise FormatError says
    to pick the columns."""
    suffix = Path(path).suffix.lower()
    if suffix not in TABULAR:
        return read_structured(path, source_lang=source_lang)
    if mapping:
        chosen = Mapping.from_dict(mapping)
        if chosen.sheet != "*":
            return read_tabular(path, chosen)
        per_sheet = []
        for name, rows in sheets_of(path).items():
            if chosen.source in headers_of(rows, chosen.header_row):
                per_sheet.append((name, read_tabular(
                    path, Mapping(**{**chosen.to_dict(), "sheet": name}))))
        if not per_sheet:
            raise FormatError(f"no sheet has a {chosen.source!r} column")
        records, _ = namespaced(per_sheet)
        return records
    sheets = sheets_of(path)
    per_sheet: List[Tuple[str, List[SourceString]]] = []
    for name, rows in sheets.items():
        if not any(any(c.strip() for c in r) for r in rows):
            continue
        proposed, confidence, reasons = propose_mapping(
            rows, sheet=name, source_lang=source_lang)
        if confidence != "high":
            raise FormatError(
                f"{Path(path).name} › {name}: pick the columns first "
                f"({'; '.join(reasons)})")
        per_sheet.append((name, read_tabular(path, proposed)))
    records, _clashes = namespaced(per_sheet)
    return records


def inspect(path: Path, *, mapping: Optional[dict] = None,
            source_lang: Optional[str] = None) -> dict:
    """What a person needs to confirm a source file before ingest."""
    path = Path(path)
    suffix = path.suffix.lower()
    out = {"file": path.name, "format": suffix.lstrip(".") or "unknown",
           "kind": ("tabular" if suffix in TABULAR else
                    "structured" if suffix in STRUCTURED else "unknown"),
           "status": "ok", "count": 0, "sample": [], "sheets": [],
           "mapping": mapping, "error": None, "expected": None,
           "warning": None}
    if out["kind"] == "unknown":
        out["status"] = "unsupported"
        out["error"] = (f"{suffix or 'this file type'} has no built-in reader "
                        f"— the agent will try to write one when the job "
                        f"starts, or convert it to one of: "
                        f"{', '.join(sorted(SUPPORTED))}")
        return out
    try:
        if out["kind"] == "tabular":
            for name, rows in sheets_of(path).items():
                if not any(any(c.strip() for c in r) for r in rows):
                    continue
                proposed, confidence, reasons = propose_mapping(
                    rows, sheet=name, source_lang=source_lang)
                use = (Mapping.from_dict(mapping) if mapping
                       and (mapping.get("sheet") in (None, name, "*"))
                       else proposed)
                out["sheets"].append({
                    "name": name, "rows": len(rows),
                    "headers": headers_of(rows, use.header_row),
                    "preview": rows[:use.header_row + PREVIEW_ROWS],
                    "proposed": proposed.to_dict(), "confidence": confidence,
                    "reasons": reasons})
            if not out["sheets"]:
                raise FormatError("the file is empty")
        records = read_source(path, mapping=mapping, source_lang=source_lang)
        out["count"] = len(records)
        out["sample"] = [{"key": r.key, "text": r.text, "context": r.context}
                         for r in records[:PREVIEW_ROWS]]
        if not records:
            out["status"], out["error"] = "empty", "no translatable text found"
        _check_count(path, out)
    except FormatError as err:
        out["status"] = ("needs_mapping" if out["kind"] == "tabular"
                         else "error")
        out["error"] = str(err)
    return out


#: A reading this far below the file's own count is flagged (#106).
COUNT_TOLERANCE = 0.9


def _check_count(path: Path, out: dict) -> None:
    """Compare the reading with an entry count taken straight from the
    file by code that shares nothing with the reader. A reader that
    returns too little does not fail; this is what notices."""
    if path.suffix.lower() not in (".po", ".pot"):
        return
    from .po_file import raw_count
    expected = raw_count(read_text(path))
    out["expected"] = expected
    if expected and out["count"] < expected * COUNT_TOLERANCE:
        out["warning"] = (f"read {out['count']} of the {expected} entries in "
                          f"the file: the reader may be missing strings")


def namespaced(records_by_file: Iterable[Tuple[str, List[SourceString]]]
               ) -> Tuple[List[SourceString], List[str]]:
    """Merge files; a key that two files use for DIFFERENT text is renamed
    `<file>::<key>` in both, so neither string is lost or merged. Returns
    (records, clashing keys)."""
    by_key: Dict[str, Dict[str, str]] = {}
    groups = list(records_by_file)
    for name, records in groups:
        for r in records:
            by_key.setdefault(r.key, {})[name] = r.text
    clashes = {k for k, texts in by_key.items()
               if len(texts) > 1 and len(set(texts.values())) > 1}
    out: List[SourceString] = []
    for name, records in groups:
        for r in records:
            out.append(r.model_copy(update={"key": f"{name}::{r.key}"})
                       if r.key in clashes else r)
    return out, sorted(clashes)


def inspect_many(paths: List[Path], *, names: Dict[str, str],
                 mappings: Dict[str, dict], source_lang: Optional[str]
                 ) -> dict:
    """Every source file of a job, as the Sources page shows them: each
    file's inspection (named by `names[str(path)]`), the keys two files
    use for different text, and whether the job can start."""
    files, groups = [], []
    for path in paths:
        mapping = mappings.get(str(path))
        report = inspect(path, mapping=mapping, source_lang=source_lang)
        report["file"] = names.get(str(path), Path(path).name)
        report["mapping_saved"] = mapping is not None
        files.append(report)
        if report["status"] == "ok":
            try:
                groups.append((report["file"], read_source(
                    path, mapping=mapping, source_lang=source_lang)))
            except FormatError:
                pass
    _, clashes = namespaced(groups)
    blocking = [f["file"] for f in files
                if f["status"] in ("needs_mapping", "error", "empty")]
    return {"files": files, "key_clashes": clashes,
            "total": sum(f["count"] for f in files),
            "ready": bool(files) and not blocking, "blocking": blocking}
