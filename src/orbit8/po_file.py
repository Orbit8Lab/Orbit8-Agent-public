"""One gettext .po parser for every reader and writer in the agent (#106).

The readers used to assume Unreal exports, where every entry starts with
a unique `msgctxt`: an entry was saved only when the next `msgctxt`
arrived. A standard gettext file (Transifex, Weblate, Poedit) has no
`msgctxt`, so each `msgid` replaced the one before and only the last
entry survived; the writer, which found entries by `msgctxt`, then
patched nothing.

Here an entry ends where gettext says it does: at a blank line, a
comment after its strings, or the next `msgctxt`/`msgid`. Each entry has
a key that the writer finds again:

- a `msgctxt` that is unique in the file is the key on its own, so
  Unreal files keep the keys they always had;
- anything else (no `msgctxt`, or one shared by several entries, as
  gettext allows) is keyed by a short hash of `msgctxt` + `msgid`, the
  identity gettext itself uses. It is stable across versions of the file
  and has no separators that a bug report's Location ID would split on.

Plural entries (`msgid_plural`, `msgstr[n]`) are read with their first
form as the translation. Obsolete entries (`#~`) and the header are not
entries.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

_KEYWORD = re.compile(r'^(msgctxt|msgid_plural|msgid|msgstr(?:\[(\d+)\])?)\s*(".*")?\s*$')
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}
_ESCAPE = re.compile(r"\\(.)", re.S)


def unescape(raw: str) -> str:
    """A PO string's escapes decoded in one pass (so `\\\\n` stays a
    backslash followed by `n`). Unknown escapes are kept as written."""
    return _ESCAPE.sub(lambda m: _ESCAPES.get(m.group(1), m.group(0)), raw)


def _quoted(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1]
    return text.strip('"')


@dataclass
class Span:
    """Where one msgstr (or msgstr[n]) sits: lines [start, end)."""
    start: int
    end: int
    form: Optional[int] = None          # None for a plain msgstr


@dataclass
class PoEntry:
    msgctxt: Optional[str] = None
    msgid: str = ""
    msgid_plural: Optional[str] = None
    #: Decoded translations; one item, or one per plural form.
    msgstr: List[str] = field(default_factory=list)
    #: The same, still escaped as in the file.
    raw_msgid: str = ""
    raw_msgstr: List[str] = field(default_factory=list)
    #: The last `#:` reference ("" when there is none).
    location: str = ""
    flags: List[str] = field(default_factory=list)
    line: int = 0                       # 1-based line of msgctxt/msgid
    spans: List[Span] = field(default_factory=list)
    key: str = ""

    @property
    def target(self) -> str:
        return self.msgstr[0] if self.msgstr else ""

    @property
    def raw_target(self) -> str:
        return self.raw_msgstr[0] if self.raw_msgstr else ""

    @property
    def fuzzy(self) -> bool:
        return "fuzzy" in self.flags

    @property
    def plural(self) -> bool:
        return self.msgid_plural is not None


def hashed_key(msgctxt: Optional[str], msgid: str) -> str:
    seed = f"{msgctxt}\x04{msgid}" if msgctxt is not None else msgid
    return "po:" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


def assign_keys(entries: Sequence[PoEntry]) -> None:
    """A msgctxt names one string when every entry carrying it has the
    same msgid (once, or a true duplicate, which keeps the shared key so
    duplicate checks still see it). A msgctxt shared by different msgids
    is a gettext category ("menu", "button"), not a name."""
    ids_by_context: dict = {}
    for e in entries:
        if e.msgctxt:
            ids_by_context.setdefault(e.msgctxt, set()).add(e.msgid)
    for e in entries:
        if e.msgctxt and len(ids_by_context[e.msgctxt]) == 1:
            e.key = e.msgctxt
        else:
            e.key = hashed_key(e.msgctxt, e.msgid)


def parse_lines(lines: Iterable[str]) -> List[PoEntry]:
    """Entries of a PO file given as lines (with or without endings)."""
    entries: List[PoEntry] = []
    cur = PoEntry()
    mode: Optional[str] = None          # ctxt | id | plural | str
    seen_id = seen_str = False
    location, flags = "", []

    def finish() -> None:
        nonlocal cur, mode, seen_id, seen_str, location, flags
        if seen_id and cur.raw_msgid:   # the header has msgid ""
            entries.append(cur)
        cur, mode, seen_id, seen_str = PoEntry(), None, False, False
        location, flags = "", []

    for index, raw_line in enumerate(lines):
        stripped = raw_line.strip().lstrip("﻿")
        if not stripped:
            if seen_str:
                finish()
            continue
        if stripped.startswith("#"):
            if seen_str:
                finish()
            if stripped.startswith("#~"):
                mode = None             # obsolete: not an entry
            elif stripped.startswith("#:"):
                location = stripped[2:].strip()
            elif stripped.startswith("#,"):
                flags += [f.strip() for f in stripped[2:].split(",") if f.strip()]
            continue
        match = _KEYWORD.match(stripped)
        if match:
            keyword, form, value = match.group(1), match.group(2), _quoted(match.group(3) or '""')
            if keyword in ("msgctxt", "msgid") and (seen_str or (keyword == "msgctxt" and seen_id)):
                finish()
            if keyword == "msgctxt":
                cur.msgctxt, mode = value, "ctxt"
                cur.line = cur.line or index + 1
            elif keyword == "msgid":
                cur.raw_msgid, mode, seen_id = value, "id", True
                cur.line = cur.line or index + 1
                cur.location, cur.flags = location, list(flags)
            elif keyword == "msgid_plural":
                cur.msgid_plural, mode = value, "plural"
            else:
                cur.raw_msgstr.append(value)
                cur.spans.append(Span(index, index + 1,
                                      int(form) if form is not None else None))
                mode, seen_str = "str", True
            continue
        if stripped.startswith('"'):
            value = _quoted(stripped)
            if mode == "ctxt":
                cur.msgctxt = (cur.msgctxt or "") + value
            elif mode == "id":
                cur.raw_msgid += value
            elif mode == "plural":
                cur.msgid_plural = (cur.msgid_plural or "") + value
            elif mode == "str":
                cur.raw_msgstr[-1] += value
                cur.spans[-1].end = index + 1
    finish()
    for e in entries:
        e.msgctxt = unescape(e.msgctxt) if e.msgctxt is not None else None
        e.msgid = unescape(e.raw_msgid)
        if e.msgid_plural is not None:
            e.msgid_plural = unescape(e.msgid_plural)
        e.msgstr = [unescape(s) for s in e.raw_msgstr]
    assign_keys(entries)
    return entries


def read_po(path: Path) -> List[PoEntry]:
    with open(path, encoding="utf-8-sig", newline="") as handle:
        return parse_lines(handle.read().splitlines())


def plural_count(lines: Sequence[str]) -> Optional[int]:
    """`nplurals` from the header, if it says."""
    for line in lines[:60]:
        found = re.search(r"nplurals\s*=\s*(\d+)", line)
        if found:
            return int(found.group(1))
    return None


def patch_lines(lines: Sequence[str], replacements: dict, applied: List[str],
                *, render) -> List[str]:
    """Every line unchanged except the msgstr of entries whose key is in
    `replacements`, which becomes one `msgstr "<render(text)>"` line (old
    continuation lines dropped). A plural entry is patched only when the
    language has one form (its msgstr[0]); with more forms the grammar
    differs per form, so it is left for a person. Keys patched are
    appended to `applied`."""
    lines = list(lines)
    entries = parse_lines(lines)
    one_form = plural_count(lines) == 1
    swap = {}                           # start line -> (end, new line)
    for e in entries:
        if e.key not in replacements or not e.spans:
            continue
        if e.plural and not (one_form and len(e.spans) == 1):
            continue
        span = e.spans[0]
        first = lines[span.start]
        ending = first[len(first.rstrip("\r\n")):]
        indent = first[:len(first) - len(first.lstrip())]
        word = "msgstr" if span.form is None else f"msgstr[{span.form}]"
        swap[span.start] = (span.end,
                            f'{indent}{word} "{render(replacements[e.key])}"{ending}')
        applied.append(e.key)
    out: List[str] = []
    index = 0
    while index < len(lines):
        if index in swap:
            end, line = swap[index]
            out.append(line)
            index = end
            continue
        out.append(lines[index])
        index += 1
    return out


def raw_count(text: str) -> int:
    """Entries counted straight from the text, sharing no code with the
    parser: the independent count a reading is checked against. A
    `msgid ""` counts only when a continuation line follows it (a wrapped
    entry); otherwise it is the header. Obsolete `#~` lines never match."""
    filled = len(re.findall(r'^[ \t]*msgid[ \t]+"[^"\r\n]', text, re.M))
    wrapped = len(re.findall(r'^[ \t]*msgid[ \t]+""[ \t]*\r?\n[ \t]*"', text, re.M))
    return filled + wrapped
