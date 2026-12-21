"""A read-only copy of a job for sandbox tasks (#100, epic #99).

A task script (a report, a delivery in the client's layout, a custom
LQA rule) needs the job's strings, types, translations and glossary. It
never gets the job folder: it gets this snapshot, one JSON file copied
into the sandbox, and the sandbox's file guard refuses every path
outside its own folder. So a task can read everything it needs and
change nothing.

Shape (version 1):

    {"version": 1, "job_id", "game", "source_lang", "target_locales",
     "stage",
     "strings": [{"uid", "keys", "text", "context", "type",
                  "type_confidence", "group_id", "seq"}],
     "translations": {"<locale>": [{"uid", "target", "status",
                                    "resolution", "findings": [...]}]},
     "glossary": {"<locale>": [{"term", "translation", "type", "tier",
                                "locked"}]}}

`orbit8_read.job_data()` loads it inside the sandbox.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from .memory import RunDB

VERSION = 1
FILENAME = "job.json"


def _strings(db: RunDB) -> List[Dict[str, Any]]:
    return [{"uid": s["uid"], "keys": s["keys"], "text": s["text"],
             "context": s["context"], "type": s["domain"],
             "type_confidence": s["confidence"],
             "group_id": s.get("group_id"), "seq": s.get("seq")}
            for s in db.all_segments()]


def _translations(db: RunDB) -> List[Dict[str, Any]]:
    return [{"uid": s["uid"], "target": s["target"], "status": s["status"],
             "resolution": s["resolution"],
             "findings": [{"bug_type": str(getattr(f.bug_type, "value", f.bug_type)),
                           "severity": str(getattr(f.severity, "value", f.severity)),
                           "message": f.message,
                           "suggested_fix": f.suggested_fix}
                          for f in s["findings"]]}
            for s in db.all_segments()]


def _glossary(job, locale: str) -> List[Dict[str, Any]]:
    try:
        glossary = job._glossary(locale)
    except Exception:                    # no glossary yet is not an error
        return []
    if glossary is None:
        return []
    out = []
    for term in glossary.terms.values():
        data = term.model_dump()
        out.append({"term": data["term"], "translation": data["translation"],
                    "type": data.get("type"), "tier": data.get("tier"),
                    "locked": bool(data.get("locked"))})
    return sorted(out, key=lambda t: t["term"])


def snapshot(job, *, locales: Optional[List[str]] = None) -> Dict[str, Any]:
    """Everything a task may read about `job`, as plain data."""
    intake = job._intake()
    wanted = [loc for loc in (locales or intake.target_locales)
              if loc in intake.target_locales]
    stage = job.derive()
    data: Dict[str, Any] = {
        "version": VERSION, "job_id": job.store.job_id, "game": intake.game,
        "source_lang": intake.source_lang,
        "target_locales": list(intake.target_locales),
        "stage": str(getattr(stage, "value", stage)),
        "strings": [], "translations": {}, "glossary": {}}
    for locale in wanted:
        path = job.store.run_db_path(locale)
        if path.exists():
            db = RunDB(path)
            if not data["strings"]:
                data["strings"] = _strings(db)
            data["translations"][locale] = _translations(db)
        data["glossary"][locale] = _glossary(job, locale)
    return data


def write_snapshot(job, directory: Path, **kw) -> Path:
    path = Path(directory) / FILENAME
    path.write_text(json.dumps(snapshot(job, **kw), ensure_ascii=False),
                    encoding="utf-8")
    return path
