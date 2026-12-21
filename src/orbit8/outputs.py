"""Job outputs: every file a job produced, wherever it was written.

The stage tree (`jobs/<id>/sN/`) holds the controller's JSON artifacts,
but the files a client actually receives — the LQA bug report xlsx, the
LQA summary md, glossary sheets, PO deliveries — are written by chat
tools into the PROJECT folder (`30-deliverables/`, `40-reference/`, or
wherever the operator pointed `out_dir`). Those folders are shared by
every job in the project, so listing them would show one job another
job's reports.

So each job keeps a manifest, `jobs/<id>/outputs.json`, of the files
ITS tools wrote. The listing API reads the stage tree plus that manifest,
and the download API serves only files in one of the two — the manifest
is the allowlist that keeps a download route from becoming a way to read
arbitrary project files.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional

MANIFEST_NAME = "outputs.json"

# Folders inside a job dir that are runtime state, not something a person
# would open: SQLite run state, smoke scratch, chat traces.
# `snapshots/` and `revoked/` hold copies of stage files taken at each
# approval and archived by an undo (#39). Listing them buried the job's
# real files under one duplicate per gate. `steps/` holds each step's
# outputs as it left them (timeline.py, #72); the Status bar serves those.
_SKIP_DIRS = {"runs", "smoke", "assets", "chat-traces", "chat",
              "glossary-imports", "snapshots", "revoked", "steps",
              "rewound"}
_SKIP_SUFFIXES = {".db", ".db-wal", ".db-shm", ".lock", ".tmp"}
_SKIP_NAMES = {"job.json", MANIFEST_NAME, ".DS_Store", "post_edit_lqa.json"}

# Tools that can write files. Read-only tools are not scanned at all, so
# a path they merely mention is never mistaken for an output.
WRITING_TOOLS = {
    "standardize", "update_glossary", "translate_po", "glossary_from_sheet",
    "lqa_report", "lqa_run", "scan_po", "add_glossary_terms",
    "extract_glossary", "compare_po", "deliver_po",
}

_LOCALE_RE = re.compile(
    r"(?:^|[._-])([a-z]{2}(?:-[A-Za-z]{2,4})?)"
    r"(?:\.[A-Za-z0-9]+)?\.(?:xlsx|xlsm|md|json|jsonl|csv|tsv|po|tbx)$")
# Words that look like a two-letter locale in a filename but are not one.
_NOT_LOCALES = {"v1", "v2", "v3", "pe", "qa", "tm", "id"}

_TERMS_RE = re.compile(r"(?:^|[._-])terms?(?:[._-]|$)")

_lock = threading.Lock()


# ---------------------------------------------------------- classification

def classify(filename: str, *, tool: Optional[str] = None,
             rel_dir: str = "") -> str:
    """What a person would call this file. Drives grouping in the UI.

    glossary · lqa_report · delivery · translation · source · export ·
    stage (an internal controller artifact).
    """
    low = filename.lower()
    top = rel_dir.split("/", 1)[0] if rel_dir else ""
    if top == "10-received":
        return "source"
    if (tool == "deliver_po" or "delivery" in low
            or "-po-delivery" in rel_dir):
        return "delivery"
    if ("bug_report" in low or "lqa_summary" in low or "tech_summary" in low
            or "lqa_pe_form" in low or tool in ("lqa_report", "scan_po")):
        return "lqa_report"
    if ("glossary" in low or _TERMS_RE.search(low)
            or tool in ("update_glossary", "glossary_from_sheet",
                        "extract_glossary", "add_glossary_terms")):
        return "glossary"
    if (low.startswith("translated.") or "mtpe" in low
            or tool == "translate_po"):
        return "translation"
    if top == "exports" or tool is not None:
        return "export"
    if top == "s5" and low.endswith(".json"):
        return "lqa_report"
    return "stage"


def locale_of(filename: str) -> Optional[str]:
    m = _LOCALE_RE.search(filename)
    if not m or m.group(1).lower() in _NOT_LOCALES:
        return None
    return m.group(1)


# ---------------------------------------------------------------- manifest

def manifest_path(job_dir: Path) -> Path:
    return Path(job_dir) / MANIFEST_NAME


def load_manifest(job_dir: Path) -> List[dict]:
    path = manifest_path(job_dir)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [e for e in data if isinstance(e, dict) and e.get("path")]


def record_outputs(job_dir: Path, paths: Iterable[Path], *, tool: str,
                   locale: Optional[str] = None) -> List[dict]:
    """Add files to the job's manifest; a re-written path is updated in
    place rather than listed twice. Returns the entries written."""
    entries = []
    now = datetime.now(timezone.utc).isoformat()
    for p in paths:
        p = Path(p).resolve()
        if not p.is_file():
            continue
        entries.append({
            "path": str(p), "tool": tool,
            "kind": classify(p.name, tool=tool),
            "locale": locale or locale_of(p.name),
            "recorded_at": now})
    if not entries:
        return []
    with _lock:
        current = {e["path"]: e for e in load_manifest(job_dir)}
        for e in entries:
            current[e["path"]] = e
        _atomic_write(manifest_path(job_dir), list(current.values()))
    return entries


def _atomic_write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ------------------------------------------------------ detecting outputs

def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)


def written_files(args: dict, result: str, *, since: float,
                  resolve) -> List[Path]:
    """Files a tool call wrote: paths named in its args or result that
    were modified during the call, plus files modified during the call
    alongside them (a report's companion summary sits next to it but is
    not always named in the result).

    Only the directories a call names are scanned, never the whole
    project, and only files touched after `since` count — so an input
    path echoed back in a result is not mistaken for an output.
    `resolve` maps a raw string to an absolute path inside the project,
    or raises.
    """
    try:
        parsed = json.loads(result)
    except (TypeError, ValueError):
        parsed = None
    dirs, files = set(), set()
    # A file named in the RESULT is an output, so its folder is scanned
    # for companions. A file named in the ARGS is usually an input; it
    # counts only if the call itself modified it (an in-place glossary
    # edit), and its folder is not scanned. A folder in either (out_dir)
    # is where the call was told to write, so it is scanned.
    for raw, from_result in ([(s, False) for s in _strings(args)]
                             + [(s, True) for s in _strings(parsed)]):
        if not raw or len(raw) > 1024 or "\n" in raw:
            continue
        try:
            p = Path(resolve(raw))
        except Exception:
            continue
        if p.is_dir():
            dirs.add(p)
        elif p.is_file():
            files.add(p)
            if from_result:
                dirs.add(p.parent)
    found = {f.resolve() for f in files
             if _listable(f.name) and f.stat().st_mtime >= since}
    for d in dirs:
        try:
            children = list(d.iterdir())
        except OSError:
            continue
        for child in children:
            if (child.is_file() and _listable(child.name)
                    and child.stat().st_mtime >= since):
                found.add(child.resolve())
    return sorted(found)


def _listable(name: str) -> bool:
    return (name not in _SKIP_NAMES and not name.startswith(".")
            and Path(name).suffix.lower() not in _SKIP_SUFFIXES)


# ---------------------------------------------------------------- listing

def list_job_files(job_dir: Path, project_root: Path) -> List[dict]:
    """Every file worth showing for a job: its stage tree, its source
    upload, its exports, and the manifest's outputs elsewhere in the
    project. `path` is relative to the project root — readable, stable,
    and the id the download route takes."""
    job_dir, project_root = Path(job_dir).resolve(), Path(project_root).resolve()
    out: Dict[str, dict] = {}

    for f in sorted(job_dir.rglob("*")):
        rel_job = f.relative_to(job_dir)
        if (not f.is_file() or not _listable(f.name)
                or rel_job.parts[0] in _SKIP_DIRS):
            continue
        rel_dir = rel_job.parent.as_posix()
        stage, attempt = _stage_of(rel_job)
        out[str(f)] = _entry(f, project_root, stage=stage, attempt=attempt,
                             kind=classify(f.name, rel_dir=rel_dir))

    for e in load_manifest(job_dir):
        f = Path(e["path"])
        if str(f) in out or not f.is_file() or not _inside(f, project_root):
            continue
        out[str(f)] = _entry(f, project_root, kind=e.get("kind") or "export",
                             locale=e.get("locale"), tool=e.get("tool"))
    return list(out.values())


def _stage_of(rel: Path):
    parts = rel.parts
    m = re.fullmatch(r"s(\d)", parts[0]) if parts else None
    if not m:
        return None, None
    a = (re.fullmatch(r"attempt-(\d+)", parts[1])
         if len(parts) > 2 else None)
    return int(m.group(1)), (int(a.group(1)) if a else None)


def _entry(f: Path, project_root: Path, *, kind: str,
           stage: Optional[int] = None, attempt: Optional[int] = None,
           locale: Optional[str] = None, tool: Optional[str] = None) -> dict:
    st = f.stat()
    return {
        "path": f.relative_to(project_root).as_posix(),
        "filename": f.name,
        "ext": f.suffix.lower().lstrip("."),
        "kind": kind,
        "stage": stage,
        "attempt": attempt,
        "locale": locale or locale_of(f.name),
        "size": st.st_size,
        "modified_at": datetime.fromtimestamp(
            st.st_mtime, timezone.utc).isoformat(),
        "tool": tool,
    }


def _inside(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root)
    except OSError:
        return False


def resolve_job_file(job_dir: Path, project_root: Path,
                     rel: str) -> Optional[Path]:
    """Map a listed `path` back to a file, or None if it is not one this
    job may serve. Allowed: inside the job dir (minus runtime state), or
    recorded in the job's manifest. Everything else in the project —
    including other jobs' deliverables — is refused."""
    job_dir, project_root = Path(job_dir).resolve(), Path(project_root).resolve()
    if not rel or "\x00" in rel or Path(rel).is_absolute():
        return None
    try:
        f = (project_root / rel).resolve()
    except (OSError, ValueError):
        return None
    if not f.is_file() or not f.is_relative_to(project_root):
        return None
    if f.is_relative_to(job_dir):
        rel_job = f.relative_to(job_dir)
        if rel_job.parts[0] in _SKIP_DIRS or not _listable(f.name):
            return None
        return f
    allowed = {str(Path(e["path"]).resolve()) for e in load_manifest(job_dir)}
    return f if str(f) in allowed else None


def now() -> float:
    """Start-of-call timestamp for `written_files`. Backed off slightly so
    a filesystem with coarse mtimes cannot place an output before it."""
    return time.time() - 1.0
