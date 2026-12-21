"""Confirm or correct an AI-written intake script, and the client's layout
library (#64, part 3 of #53).

A source file with no built-in reader is read by a script the intake
agent writes (#63). Until now that script's output went straight into the
job: nobody saw it, and the next job with the same layout paid for a new
one. Now, on the Sources page and before the job starts:

1. **Write.** "Read it with AI" runs the intake agent in the background.
   The script is stored for this job, unconfirmed, with the count, the
   first records and the checks it passed.
2. **Confirm or correct.** A person confirms what it reads, or says in a
   sentence what is wrong; the agent revises the script from that (it
   must still pass every check) and the person looks again.
3. **Library.** A confirmed script is saved for the client
   (`tenants/<tenant>/layouts/<fingerprint>/`). A later file with the same
   layout is read by it with no model call; scripts for similar files
   (same kind and suffix) are the agent's first templates. Never shared
   across clients: the tenant is a path component.
4. **Gate.** On a job that requires it (every web job), a file with no
   built-in reader blocks the start until its script is confirmed, and
   ingest refuses an unconfirmed script.
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .codegen import AdapterRecord, adapter_name, layout_fingerprint
from .safe_names import safe_filename_part

#: Records shown on the Sources page for a script's output.
SAMPLE = 8
#: Similar confirmed scripts offered to the agent as templates.
NEAR_TEMPLATES = 2

_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ReviewError(ValueError):
    """A request that cannot be done; the message says why."""


# ------------------------------------------------------------ library

@dataclass
class LayoutEntry:
    fingerprint: str
    script: str
    meta: Dict[str, Any]


class LayoutLibrary:
    """One client's confirmed intake scripts, keyed by layout."""

    def __init__(self, root: Path, tenant: str = "default"):
        tenant = tenant or "default"
        if safe_filename_part(tenant) != tenant:
            raise ReviewError(f"invalid tenant id {tenant!r}")
        self.dir = Path(root) / "tenants" / tenant / "layouts"

    def get(self, fingerprint: str) -> Optional[LayoutEntry]:
        folder = self.dir / fingerprint
        script, meta = folder / "script.py", folder / "meta.json"
        if not (script.exists() and meta.exists()):
            return None
        return LayoutEntry(fingerprint, script.read_text(encoding="utf-8"),
                           json.loads(meta.read_text(encoding="utf-8")))

    def save(self, fingerprint: str, script: str,
             meta: Dict[str, Any]) -> LayoutEntry:
        """Saved as the current script for this layout; an earlier one is
        kept as `script.v<n>.py`, never overwritten."""
        folder = self.dir / fingerprint
        with _lock:
            folder.mkdir(parents=True, exist_ok=True)
            current = folder / "script.py"
            if current.exists():
                n = len(list(folder.glob("script.v*.py"))) + 1
                current.replace(folder / f"script.v{n}.py")
            current.write_text(script, encoding="utf-8")
            (folder / "meta.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2),
                encoding="utf-8")
        return LayoutEntry(fingerprint, script, meta)

    def entries(self) -> List[LayoutEntry]:
        if not self.dir.exists():
            return []
        out = [self.get(f.name) for f in sorted(self.dir.iterdir())
               if f.is_dir()]
        return [e for e in out if e is not None]

    def near(self, suffix: str, kind: Optional[str], *,
             exclude: Optional[str] = None) -> List[Tuple[str, str]]:
        """Confirmed scripts for similar files, newest first, as
        [(template id, code)]."""
        similar = [e for e in self.entries()
                   if e.fingerprint != exclude
                   and e.meta.get("suffix") == suffix
                   and (kind is None or e.meta.get("kind") == kind)]
        similar.sort(key=lambda e: e.meta.get("confirmed_at") or "",
                     reverse=True)
        return [(f"client-layout-{e.fingerprint}", e.script)
                for e in similar[:NEAR_TEMPLATES]]


def library(job) -> LayoutLibrary:
    return LayoutLibrary(job.store.root, job.control.get("tenant_id")
                         or "default")


# --------------------------------------------------------- the job side

def required(job) -> bool:
    """Web jobs confirm every AI-written intake script before ingest."""
    return bool(job.control.get("confirm_intake_scripts"))


def needs_script(report: Dict[str, Any]) -> bool:
    """A file only a script can read: no built-in reader for its type."""
    return report.get("status") == "unsupported"


def record(job, path: Path) -> Optional[AdapterRecord]:
    name = adapter_name(path)
    if not job.store.exists(1, name):
        return None
    return job.store.read(1, name, AdapterRecord)


def _store(job, path: Path, rec: AdapterRecord, produced_by: str,
           fingerprint: Optional[str] = None) -> AdapterRecord:
    job.store.write(1, adapter_name(path), rec, produced_by=produced_by,
                    model_fingerprint=fingerprint)
    return rec


def _sample(records) -> List[dict]:
    return [{"key": r.key, "text": r.text, "context": r.context}
            for r in records[:SAMPLE]]


def _kind(path: Path) -> Optional[str]:
    from . import intake_checks as ic
    try:
        return ic.profile(path).get("kind")
    except Exception:                                   # noqa: BLE001
        return None


def adopt_from_library(job, path: Path) -> Optional[AdapterRecord]:
    """The client confirmed a script for this layout on an earlier job:
    run it here (no model call) and, if it still passes every check on
    this file, use it as confirmed."""
    adopted = adopt(job, path)
    return adopted[0] if adopted else None


def adopt(job, path: Path):
    """`adopt_from_library`, also returning the records it read."""
    from . import intake_agent
    entry = library(job).get(layout_fingerprint(path))
    if entry is None:
        return None
    try:
        records, report = intake_agent.test_script(
            entry.script, path, job._intake().source_lang)
    except ValueError:
        return None
    if not report.passed:
        return None
    import hashlib
    rec = AdapterRecord(
        suffix=path.suffix, script=entry.script, attempts=0,
        sample_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        record_count=len(records), layout=layout_fingerprint(path),
        checks=report.as_dict(), sample=_sample(records),
        confirmed_by=entry.meta.get("confirmed_by"),
        confirmed_at=entry.meta.get("confirmed_at"), origin="library")
    return _store(job, path, rec, "code:layout-library@1"), records


def write(job, path: Path, provider, *, by: Optional[str] = None,
          correction: Optional[str] = None,
          instruction: Optional[str] = None) -> Dict[str, Any]:
    """Write this file's intake script, or revise it from a person's
    correction. The result is stored unconfirmed."""
    from . import intake_agent
    path = Path(path)
    current = record(job, path)
    if correction and current is None:
        raise ReviewError(f"{path.name} has no intake script to correct yet")
    intake = job._intake()
    lib = library(job)
    result = intake_agent.write_adapter(
        provider, path, source_lang=intake.source_lang,
        targets=list(intake.target_locales), game=intake.game,
        instruction=(instruction or intake.notes or ""),
        root=job.store.root,
        tenant=job.control.get("tenant_id") or "default",
        start_from=current.script if (correction and current) else None,
        correction=correction,
        extra_templates=lib.near(path.suffix.lower(), _kind(path),
                                 exclude=layout_fingerprint(path)))
    rec = result.record.model_copy(update={
        "sample": _sample(result.records), "origin": "agent",
        "confirmed_by": None, "confirmed_at": None,
        "corrections": ((current.corrections if current else [])
                        + ([correction.strip()] if correction else []))})
    _store(job, path, rec, "agent:intake@2", result.fingerprint)
    return {"file": path.name, "count": rec.record_count,
            "attempts": rec.attempts, "revised": bool(correction),
            "templates": rec.templates}


def confirm(job, path: Path, *, by: Optional[str]) -> Dict[str, Any]:
    """A person confirms what the script reads: ingest may use it, and it
    is saved to the client's layout library."""
    path = Path(path)
    rec = record(job, path)
    if rec is None:
        raise ReviewError(f"{path.name} has no intake script to confirm; "
                          f"read it with AI first")
    at = _now()
    rec = rec.model_copy(update={"confirmed_by": by, "confirmed_at": at})
    _store(job, path, rec, f"human:{by or 'console'}:confirm-intake")
    fingerprint = rec.layout or layout_fingerprint(path)
    library(job).save(fingerprint, rec.script, {
        "suffix": path.suffix.lower(), "kind": _kind(path),
        "file": path.name, "job_id": job.job_id,
        "record_count": rec.record_count, "checks": rec.checks,
        "corrections": rec.corrections,
        "confirmed_by": by, "confirmed_at": at})
    return {"file": path.name, "count": rec.record_count,
            "confirmed_by": by, "saved_for_client": True}


def state(rec: Optional[AdapterRecord]) -> str:
    if rec is None:
        return "none"
    return "confirmed" if rec.confirmed_by or rec.confirmed_at else "pending"


def describe(rec: Optional[AdapterRecord]) -> Optional[Dict[str, Any]]:
    """What the Sources page shows for a file's intake script."""
    if rec is None:
        return None
    return {"state": state(rec), "origin": rec.origin,
            "count": rec.record_count, "sample": rec.sample,
            "checks": rec.checks, "script": rec.script,
            "attempts": rec.attempts, "corrections": rec.corrections,
            "confirmed_by": rec.confirmed_by,
            "confirmed_at": rec.confirmed_at}


def apply(job, data: Dict[str, Any], paths: List[Path]) -> Dict[str, Any]:
    """Fold each file's intake script into `source_formats.inspect_many`'s
    overview: a confirmed script makes the file `ok` (its count and
    sample); a pending one is `needs_confirmation`; none is `needs_script`
    when the job requires confirmation. Recomputes `ready`/`blocking`."""
    for report, path in zip(data["files"], paths):
        if not needs_script(report):
            continue
        rec = record(job, path) or adopt_from_library(job, path)
        report["script"] = describe(rec)
        if state(rec) == "confirmed":
            report.update(status="ok", count=rec.record_count,
                          sample=rec.sample[:5], error=None)
        elif state(rec) == "pending":
            report.update(status="needs_confirmation", count=rec.record_count,
                          sample=rec.sample[:5],
                          error="check what the AI's script reads, then "
                                "confirm it or say what is wrong")
        elif required(job):
            report.update(status="needs_script",
                          error=(f"{report.get('format') or 'this'} file has "
                                 f"no built-in reader: let the AI read it, "
                                 f"then confirm what it reads"))
    blocking = [f["file"] for f in data["files"]
                if f["status"] in ("needs_mapping", "error", "empty",
                                   "needs_script", "needs_confirmation")]
    data["blocking"] = blocking
    data["ready"] = bool(data["files"]) and not blocking
    data["total"] = sum(f.get("count") or 0 for f in data["files"])
    return data


def waiting(job) -> List[str]:
    """Source files whose intake script still needs a person (job facts)."""
    out = []
    for p in job.control.get("source_files", []):
        path = Path(p)
        from .source_formats import SUPPORTED
        if path.suffix.lower() in SUPPORTED:
            continue
        rec = record(job, path)
        if state(rec) != "confirmed" and (rec or required(job)):
            step = "check and confirm" if rec else "read it with AI"
            out.append(f"{path.name} ({step})")
    return out
