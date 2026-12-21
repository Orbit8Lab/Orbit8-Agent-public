"""`orbit8_read`: the helper module intake scripts import inside the
sandbox (#63). Kept as source text: the sandbox runs isolated and cannot
import the agent package, so this file is written next to the script.

Scripts written against these helpers are shorter, and the parts every
script gets wrong by hand (spreadsheet cells as text, encodings, a valid
and deterministic output) are done once, here.
"""

HELPERS = r'''
"""Helpers for Orbit8 intake scripts. Import with: from orbit8_read import *"""
import csv, io, json, sys

__all__ = ["sheets", "rows", "cell", "find_header", "text", "lines", "emit",
           "job_data", "translations", "glossary"]


def cell(value):
    """A spreadsheet cell as the text the client typed: '' for empty,
    whole numbers without '.0'."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _decode(raw):
    for enc in ("utf-8-sig", "utf-16", "gb18030", "shift_jis", "cp1252"):
        try:
            if enc == "utf-16" and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                continue
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def text(path):
    """The file as text, whatever its encoding."""
    with open(path, "rb") as f:
        return _decode(f.read())


def lines(path):
    """[(line_number, line)] for every line, 1-based."""
    return list(enumerate(text(path).splitlines(), 1))


def sheets(path):
    """{sheet name: rows}; each row a list of cell texts. Works for .xlsx,
    .xlsm, .xls, .csv and .tsv (one sheet named after the file)."""
    lower = path.lower()
    if lower.endswith((".csv", ".tsv")):
        body = text(path)
        delimiter = "\t" if lower.endswith(".tsv") else ","
        if not lower.endswith(".tsv") and body.strip():
            try:
                delimiter = csv.Sniffer().sniff(
                    body[:4096], delimiters=",;\t|").delimiter
            except csv.Error:
                pass          # the sniffer gives up on some plain files
        return {"Sheet1": [[cell(c) for c in row]
                           for row in csv.reader(io.StringIO(body),
                                                 delimiter=delimiter)]}
    if lower.endswith(".xls"):
        import xlrd
        book = xlrd.open_workbook(path)
        return {s.name: [[cell(s.cell_value(r, c)) for c in range(s.ncols)]
                         for r in range(s.nrows)] for s in book.sheets()}
    import openpyxl
    book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    out = {}
    for ws in book.worksheets:
        out[ws.title] = [[cell(c) for c in row]
                         for row in ws.iter_rows(values_only=True)]
    return out


def rows(path, sheet=None):
    """The rows of one sheet (the first when `sheet` is None)."""
    book = sheets(path)
    if sheet is None:
        return next(iter(book.values()), [])
    return book[sheet]


def find_header(table, *names, within=10):
    """Index (0-based) of the first row among the top `within` that holds
    any of `names` (compared without case or surrounding spaces), and the
    {name: column index} it found. (None, {}) when no row matches."""
    wanted = {n.strip().lower() for n in names}
    for i, row in enumerate(table[:within]):
        found = {c.strip().lower(): j for j, c in enumerate(row)
                 if c.strip().lower() in wanted}
        if found:
            return i, found
    return None, {}


def job_data(path=None):
    """The job snapshot a task was given (job_data.py): its strings with
    types, translations per locale and glossary. Read-only: the job
    itself is not reachable from here. Defaults to sys.argv[1]."""
    with open(path or sys.argv[1], encoding="utf-8") as f:
        return json.load(f)


def translations(data, locale):
    """[{uid, keys, text, type, context, target, status, findings}] for one
    locale: each string joined with its translation."""
    by_uid = {t["uid"]: t for t in data["translations"].get(locale, [])}
    out = []
    for s in data["strings"]:
        t = by_uid.get(s["uid"], {})
        out.append({**s, "target": t.get("target"), "status": t.get("status"),
                    "findings": t.get("findings", [])})
    return out


def glossary(data, locale):
    """{term: translation} for one locale."""
    return {g["term"]: g["translation"] for g in data["glossary"].get(locale, [])}


_REVIEW_FIELDS = ("final", "current", "suggested", "type", "keep", "note")


def _emit_pairs(records):
    out, seen = [], set()
    for r in records:
        key, source = str(r["key"]), str(r.get("source") or "")
        if not source.strip():
            continue
        if key in seen:
            raise SystemExit(f"duplicate key {key!r}: make keys unique")
        seen.add(key)
        item = {"key": key, "source": source,
                "target": str(r.get("target") or "")}
        if r.get("location"):
            item["location"] = str(r["location"])
        out.append(item)
    return out


def _emit_review(records):
    out = []
    for r in records:
        term = str(r.get("term") or "")
        if not term.strip():
            continue
        item = {"term": term}
        for name in _REVIEW_FIELDS:
            value = r.get(name)
            item[name] = None if value in (None, "") else str(value)
        try:
            item["count"] = (None if r.get("count") in (None, "")
                             else float(r["count"]))
        except (TypeError, ValueError):
            item["count"] = None
        out.append(item)
    return out


def emit(records):
    """Print the extraction. Source strings: dicts with "key" and "text",
    optionally "context" (str) and "max_len" (int). Translation pairs:
    "key", "source", "target", optionally "location". Glossary review
    rows: "term" and any of final, current, suggested, type, count, keep,
    note. Blank texts are dropped; a repeated key is an error, because
    keys must identify one string each."""
    records = list(records)
    if records and "source" in records[0]:
        return json.dump(_emit_pairs(records), sys.stdout, ensure_ascii=False)
    if records and "term" in records[0]:
        return json.dump(_emit_review(records), sys.stdout, ensure_ascii=False)
    out, seen = [], set()
    for r in records:
        key, value = str(r["key"]), str(r.get("text", ""))
        if not value.strip():
            continue
        if key in seen:
            raise SystemExit(f"duplicate key {key!r}: make keys unique")
        seen.add(key)
        item = {"key": key, "text": value}
        if r.get("context"):
            item["context"] = str(r["context"])
        if r.get("max_len") not in (None, ""):
            try:
                item["max_len"] = int(float(r["max_len"]))
            except (TypeError, ValueError):
                pass
        out.append(item)
    json.dump(out, sys.stdout, ensure_ascii=False)
'''
