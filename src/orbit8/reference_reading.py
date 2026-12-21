"""Reading a client's reference files the way source files are read.

Shared by translation memories (#142, tm_files.py) and glossaries (#143,
glossary_files.py). A file is read, in order, by:

1. **built-in readers** for every source format: files that carry
   translations give pairs directly (.po msgid/msgstr, .xlf/.xliff
   source/target, .tmx, .tbx); spreadsheets give pairs from their source
   and target columns, proposed from the headers, an unsure proposal
   waiting for a person to pick the columns (`references.propose_table`);
2. **two single-language files** (any format `source_formats` reads),
   paired by key: automatically when language and shared keys say which
   is which, else as a person says. A flat file whose keys are source-
   language terms and whose values are translations (a JSON glossary) is
   read as pairs directly;
3. **a script the AI writes** in the sandbox (`pair_reader`, #101's
   checked loop), which a person confirms; the client's layout library
   for that kind keeps it, so the next file with that layout is read
   without AI.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import references as rf
from . import source_formats as sf

#: Two single-language files pair when this share of keys is shared.
PAIR_OVERLAP = 0.5
SAMPLE = 5
KINDS = ("tm", "glossary")


class ReadError(ValueError):
    """A request about a reference file that cannot be done as asked."""


TMError = ReadError                     # the name tm_files callers know


# ------------------------------------------------------------- reading

@dataclass
class Side:
    """A single-language file: one side of a pair."""
    lang: Optional[str]
    texts: Dict[str, str]                       # key → text


@dataclass
class View:
    """What one reference file is, as read now."""
    name: str
    file: str
    status: str = "ok"
    #: po · xliff · tmx · tbx · table · two files · pairs · script
    reader: Optional[str] = None
    pairs: Dict[str, List[dict]] = field(default_factory=dict)
    error: Optional[str] = None
    warnings: List[dict] = field(default_factory=list)
    #: a single-language file: its language, and the file it pairs with
    side: Optional[Side] = None
    partner: Optional[str] = None
    #: the AI-written script, when one reads it
    script: Optional[dict] = None

    def counts(self) -> Dict[str, int]:
        return {loc: len(p) for loc, p in self.pairs.items() if p}


def _langs(job) -> Tuple[str, List[str]]:
    intake = job._intake()
    return intake.source_lang, list(intake.target_locales)


def _locale_for(lang: Optional[str], locales: Sequence[str]) -> Optional[str]:
    if not lang:
        return None
    return next((loc for loc in locales if rf._matches(lang, loc)), None)


def _file_locale(path: Path, text_lang: Optional[str],
                 locales: Sequence[str]) -> Optional[str]:
    """The job locale a translated file is in: the file's own metadata,
    then its name, then the job when it has one target language."""
    from .outputs import locale_of
    return (_locale_for(text_lang, locales)
            or _locale_for(locale_of(path.name), locales)
            or (locales[0] if len(locales) == 1 else None))


def _pair(key: Optional[str], source: str, target: str, file: str,
          **extra) -> dict:
    """One pair; a glossary's type and note ride along when present."""
    return {"key": key, "source": source, "target": target, "file": file,
            **{k: v for k, v in extra.items() if v}}


def _from_refs(view: View, rows_by_locale: Dict[str, List[dict]]) -> None:
    view.pairs = {loc: [_pair(p.get("key"), p["source"], p["target"],
                              view.name, type=p.get("type"),
                              note=p.get("note"), status=p.get("status"))
                        for p in rows]
                  for loc, rows in rows_by_locale.items()}


def _flat_pairs(side: Side, source_lang: str, locales
                ) -> Optional[Tuple[str, Dict[str, str]]]:
    """A flat file whose keys are source-language terms and whose values
    are translations ({"传说之剑": "Legendary Sword"}): (locale, pairs)."""
    from . import intake_checks as ic
    keys = list(side.texts)[:200]
    values = [side.texts[k] for k in keys]

    def script(texts):
        found = [ic.script_of(t) for t in texts]
        found = [f for f in found if f]
        return max(set(found), key=found.count) if found else None

    key_script, value_script = script(keys), script(values)
    if (not key_script or not value_script or key_script == value_script
            or key_script not in ic._expected(source_lang)):
        return None
    targets = [loc for loc in locales if value_script in ic._expected(loc)]
    if len(targets) != 1:
        return None
    return targets[0], dict(side.texts)


def _po(view: View, path: Path, locales) -> Optional[Side]:
    """Pairs of a translated .po; a .po with no translations is a side."""
    from .existing_translations import _language_of
    from .po_file import read_po
    entries = read_po(path)
    filled = [e for e in entries if e.target.strip() and not e.fuzzy]
    if not filled:
        return Side(None, {e.key: e.msgid for e in entries if e.msgid})
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    locale = _file_locale(path, _language_of(text), locales)
    if locale is None:
        raise TMError("say which language this file is in: its Language: "
                      "header and its name don't name one of the job's")
    view.pairs = {locale: [_pair(e.key, e.msgid, e.target, view.name)
                           for e in filled]}
    skipped = len(entries) - len(filled)
    if skipped:
        view.warnings.append({"check": "untranslated", "message": (
            f"{skipped} {'entry is' if skipped == 1 else 'entries are'} "
            f"untranslated or fuzzy and not used")})
    return None


def _xliff(view: View, path: Path, locales) -> Optional[Side]:
    """Pairs of an XLIFF 1.2 or 2.x file with targets."""
    try:
        root = sf._xml_root(path)
    except sf.FormatError as err:
        raise TMError(str(err)) from None
    lang = None
    for el in root.iter():
        name = sf._local(el.tag)
        lang = lang or el.get("target-language") or el.get("trgLang")
        if name in ("xliff", "file") and lang:
            break
    pairs, sources = [], {}
    for unit in (el for el in root.iter()
                 if sf._local(el.tag) in ("trans-unit", "unit")):
        key = unit.get("resname") or unit.get("id") or unit.get("name")
        source = next((sf._text_of(s) for s in unit.iter()
                       if sf._local(s.tag) == "source"), "")
        target = next((sf._text_of(t) for t in unit.iter()
                       if sf._local(t.tag) == "target"), "")
        if source.strip():
            sources[key or source] = source
            if target.strip():
                pairs.append((key, source, target))
    if not pairs:
        return Side(None, sources)
    locale = _file_locale(path, lang, locales)
    if locale is None:
        raise TMError("say which language this file is in: it names none of "
                      "the job's languages")
    view.pairs = {locale: [_pair(k, s, t, view.name) for k, s, t in pairs]}
    return None


def _side_lang(side: Side, path: Path, source_lang: str,
               locales: Sequence[str], chosen: Optional[str]) -> Optional[str]:
    """A single-language file's language: what a person said, its name,
    then its writing system when that tells source from target."""
    from . import intake_checks as ic
    from .outputs import locale_of
    if chosen:
        return chosen
    named = locale_of(path.name)
    if named and rf._matches(named, source_lang):
        return source_lang
    if _locale_for(named, locales):
        return _locale_for(named, locales)
    scripts = [ic.script_of(t) for t in list(side.texts.values())[:200]]
    scripts = [s for s in scripts if s]
    if not scripts:
        return None
    top = max(set(scripts), key=scripts.count)
    in_source = top in ic._expected(source_lang)
    targets = [loc for loc in locales if top in ic._expected(loc)]
    if in_source and not targets:
        return source_lang
    if targets and not in_source and len(targets) == 1:
        return targets[0]
    return None


def _read_one(refs, entry: dict, source_lang: str, locales) -> View:
    path = refs.path_of(entry)
    view = View(name=entry["name"], file=entry["file"])
    suffix = path.suffix.lower()
    script = entry.get("script")
    try:
        if script:
            view.reader, view.script = "script", script
            _scripted(view, path, script, entry, source_lang, locales)
            if not script.get("confirmed_at"):
                view.status = "script_pending"
            return view
        side = None
        if suffix == ".po":
            view.reader = "po"
            side = _po(view, path, locales)
        elif suffix in (".xlf", ".xliff"):
            view.reader = "xliff"
            side = _xliff(view, path, locales)
        elif suffix in (".tmx", ".tbx"):
            view.reader = suffix.lstrip(".")
            _from_refs(view, refs.pairs(entry))
        elif suffix in sf.TABULAR:
            view.reader = "table"
            _from_refs(view, refs.pairs(entry))
        elif suffix in sf.SUPPORTED:
            view.reader = "file"
            side = Side(None, {r.key: r.text for r in sf.read_source(
                path, source_lang=source_lang)})
        else:
            view.status = "needs_script"
            view.error = (f"no built-in reader for {suffix or 'this file'}; "
                          f"let the AI read it")
            return view
        if side is not None:
            flat = (None if entry.get("partner")
                    else _flat_pairs(side, source_lang, locales))
            if flat is not None:
                locale, pairs = flat
                view.reader = "pairs"
                view.pairs = {locale: [_pair(None, k, v, view.name)
                                       for k, v in pairs.items() if v.strip()]}
            else:
                side.lang = _side_lang(side, path, source_lang, locales,
                                       entry.get("lang"))
                view.side = side
                view.status = "needs_partner"
                return view
    except rf.ReferenceError as err:
        message = str(err)
        if message.startswith("needs_mapping: "):
            view.status, view.error = "needs_mapping", message.split(": ", 1)[1]
        else:
            view.status, view.error = "needs_script", message
        return view
    except (ReadError, sf.FormatError, ValueError) as err:
        view.status, view.error = "needs_script", str(err)
        return view
    _checked(view, locales)
    return view


def _scripted(view: View, path: Path, script: dict, entry: dict,
              source_lang: str, locales) -> None:
    """Pairs from the stored AI-written script (no model call)."""
    from . import pair_reader
    paths = [path]
    locale = entry.get("lang") or (locales[0] if len(locales) == 1 else None)
    if locale is None:
        raise TMError("say which of the job's languages this file holds")
    result = pair_reader.read_pairs(None, paths, source_lang=source_lang,
                                    target_lang=locale,
                                    start_from=script["code"])
    view.pairs = {locale: [_pair(k, s, t, view.name)
                           for k, s, t, _l in result.output if t.strip()]}


def _checked(view: View, locales) -> None:
    """The pair checks of #101, as warnings: a file is still a person's
    call, but they should see that its targets look wrong."""
    from . import pair_reader as pr
    for locale, pairs in view.pairs.items():
        # A do-not-translate row is meant to be copied (#143).
        rows = [(p["key"] or "", p["source"], p["target"], "") for p in pairs
                if rf.row_status(p.get("status")) != "dnt"]
        if not rows:
            continue
        for check in (pr._check_target_script(rows, locale),
                      pr._check_not_copied(rows),
                      pr._check_placeholders(rows)):
            if not check.passed:
                view.warnings.append({"check": check.name, "locale": locale,
                                      "message": check.message,
                                      "examples": check.examples})
    if not any(view.pairs.values()) and view.status == "ok":
        view.status = "empty"


def _pair_sides(views: List[View], entries: Dict[str, dict], source_lang,
                locales) -> None:
    """Pair each translated single-language file with its source side,
    named by a person or found by language and shared keys."""
    sides = [v for v in views if v.status == "needs_partner"]
    sources = [v for v in sides if v.side and v.side.lang
               and rf._matches(v.side.lang, source_lang)]
    for view in sides:
        if view in sources or view.side is None:
            continue
        chosen = entries[view.name].get("partner")
        partner = next((v for v in sides if v.name == chosen
                        and v is not view and v.side), None)
        if partner is None and not chosen:
            partner = _best_partner(view, sources)
        locale = _locale_for(view.side.lang, locales)
        if partner is None or locale is None:
            view.error = ("say which language this file is in"
                          if locale is None else
                          "upload the file it was translated from (same "
                          "keys, source language), or let the AI read it")
            continue
        view.reader, view.partner, view.status = "two files", partner.name, "ok"
        view.pairs = {locale: [
            _pair(k, partner.side.texts[k], t, view.name)
            for k, t in view.side.texts.items()
            if k in partner.side.texts and t.strip()]}
        partner.status, partner.partner = "source_side", view.name
        _checked(view, locales)
    for view in sources:
        if view.status == "needs_partner":
            view.error = ("the source-language side of a pair: upload the "
                          "translated file with the same keys")


def _best_partner(view: View, sources: List[View]) -> Optional[View]:
    """The one source-language file sharing most of this file's keys."""
    keys = set(view.side.texts)
    scored = sorted(((len(keys & set(s.side.texts)) / max(1, len(keys)), s)
                     for s in sources), key=lambda x: x[0], reverse=True)
    scored = [x for x in scored if x[0] >= PAIR_OVERLAP]
    if not scored or (len(scored) > 1 and scored[0][0] == scored[1][0]):
        return None                       # none, or no clear winner
    return scored[0][1]


def read_entries(refs, kind: str) -> List[View]:
    """Every reference file of one kind, read."""
    entries = {e["name"]: e for e in refs.entries() if e["kind"] == kind}
    views = [_read_one(refs, e, refs.source_lang, refs.locales)
             for e in entries.values()]
    _pair_sides(views, entries, refs.source_lang, refs.locales)
    return views


def read_all(job, kind: str = "tm") -> List[View]:
    """Every reference file of one kind of the job, read."""
    return read_entries(job.references(), kind)


def entry_of(refs, name: str, kind: str) -> dict:
    try:
        entry = refs.get(name)
    except KeyError:
        raise ReadError(f"{name!r} is not a reference file of this job") from None
    if entry["kind"] != kind:
        raise ReadError(f"{name} is not a {_NOUN[kind]}")
    return entry


_NOUN = {"tm": "translation memory", "glossary": "glossary"}
#: What the AI is told a file of each kind holds.
_CONTEXT = {
    "tm": "",
    "glossary": ("This file is a glossary (termbase): each pair is a short "
                 "term and its translation, not a sentence. Skip headers, "
                 "notes and section titles."),
}



# ------------------------------------------------- the AI-written script

def layouts(job, kind: str = "tm"):
    """The client's confirmed scripts for reading one kind of reference
    file, keyed by layout: the source intake's layout library, in its own
    folder (tm-layouts, glossary-layouts)."""
    from .intake_review import LayoutLibrary
    lib = LayoutLibrary(job.store.root,
                        job.control.get("tenant_id") or "default")
    lib.dir = lib.dir.parent / f"{kind}-layouts"
    return lib


def write_script(job, name: str, provider, *, kind: str = "tm",
                 by: Optional[str] = None,
                 instruction: Optional[str] = None,
                 correction: Optional[str] = None) -> dict:
    """Let the AI read a reference file in the sandbox (#101's checked
    loop). The result is stored unconfirmed: nothing is used until a
    person confirms it."""
    from . import pair_reader
    from .codegen import layout_fingerprint
    refs = job.references()
    entry = entry_of(refs, name, kind)
    source_lang, locales = _langs(job)
    locale = entry.get("lang") or (locales[0] if len(locales) == 1 else None)
    if locale is None:
        raise ReadError("say which of the job's languages this file holds "
                        "before the AI reads it")
    path = refs.path_of(entry)
    current = entry.get("script")
    if correction and not current:
        raise ReadError(f"{entry['file']} has no script to correct yet")
    context = "\n".join(x for x in (
        _CONTEXT[kind], instruction,
        f"What is wrong with the last reading: {correction}"
        if correction else None) if x)
    result = pair_reader.read_pairs(
        provider, [path], source_lang=source_lang, target_lang=locale,
        context=context, root=job.store.root,
        tenant=job.control.get("tenant_id") or "default",
        start_from=current["code"] if (correction and current) else None)
    script = {"code": result.record.script,
              "layout": layout_fingerprint(path),
              "count": len(result.output), "attempts": result.record.attempts,
              "checks": result.record.checks, "origin": "agent",
              "sample": [{"key": k, "source": s, "target": t}
                         for k, s, t, _l in result.output[:SAMPLE]],
              "written_by": by, "confirmed_by": None, "confirmed_at": None}
    refs._update(entry["name"], script=script, lang=locale)
    return {"file": entry["file"], "count": script["count"],
            "attempts": script["attempts"]}


def confirm_script(job, name: str, *, by: Optional[str],
                   kind: str = "tm") -> dict:
    """A person confirms what the script read: the file is used, and the
    script is saved for the client's next file with this layout."""
    from datetime import datetime, timezone
    refs = job.references()
    entry = entry_of(refs, name, kind)
    script = entry.get("script")
    if not script:
        raise ReadError(f"{entry['file']} has no script to confirm; let the AI "
                      f"read it first")
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    script = {**script, "confirmed_by": by, "confirmed_at": at}
    refs._update(entry["name"], script=script)
    layouts(job, kind).save(script["layout"], script["code"], {
        "suffix": Path(entry["file"]).suffix.lower(), "kind": kind,
        "file": entry["file"], "job_id": job.job_id,
        "record_count": script["count"], "confirmed_by": by,
        "confirmed_at": at})
    return {"file": entry["file"], "count": script["count"],
            "confirmed_by": by, "saved_for_client": True}


def adopt_scripts(job, kind: str = "tm") -> List[str]:
    """Files no built-in reader reads whose layout the client confirmed a
    script for: read them with it (no model call). Returns their names."""
    from . import pair_reader
    from .codegen import layout_fingerprint
    refs = job.references()
    source_lang, locales = _langs(job)
    lib = layouts(job, kind)
    adopted = []
    for view in read_all(job, kind):
        entry = refs.get(view.name)
        if view.status in ("ok", "source_side") or entry.get("script"):
            continue
        path = refs.path_of(entry)
        saved = lib.get(layout_fingerprint(path))
        locale = entry.get("lang") or (locales[0] if len(locales) == 1
                                       else None)
        if saved is None or locale is None:
            continue
        try:
            result = pair_reader.read_pairs(None, [path],
                                            source_lang=source_lang,
                                            target_lang=locale,
                                            start_from=saved.script)
        except Exception:                               # noqa: BLE001
            continue
        refs._update(entry["name"], lang=locale, script={
            "code": saved.script, "layout": layout_fingerprint(path),
            "count": len(result.output), "attempts": 0,
            "checks": result.record.checks, "origin": "library",
            "sample": [{"key": k, "source": s, "target": t}
                       for k, s, t, _l in result.output[:SAMPLE]],
            "confirmed_by": saved.meta.get("confirmed_by"),
            "confirmed_at": saved.meta.get("confirmed_at")})
        adopted.append(entry["file"])
    return adopted


