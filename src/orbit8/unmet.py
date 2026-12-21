"""Unmet requests (#100): what operators asked for that no tool or job
action could do correctly.

Before this, a request the chat couldn't handle ended with one clarifying
question, or a near-miss action, and left no trace; gaps were found only
when someone complained. Each record says which stage the job was in, the
operator's words, what kind of gap it is, the closest existing tool, and
what would be needed. The log feeds the chat eval set (#94) and shows
which tasks are worth turning into real actions or sandbox skills (#99).

One JSON-lines file per job (`<job>/unmet_requests.jsonl`); `list_all`
reads every job's under a jobs root.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

FILENAME = "unmet_requests.jsonl"
#: What kind of gap a request is (docs/skills/operations/diagnose-request.md).
KINDS = {
    "variant": "an existing action, but it lacks the option asked for",
    "no_action": "a change to the job that no action makes",
    "new_output": "a file, report or check nothing produces yet",
    "judgment": "a judgment call the system cannot verify by itself",
    "unclear": "what was asked could not be pinned down",
}
MAX_TEXT = 2000


class UnmetError(ValueError):
    pass


def record(job_dir: Path, *, request: str, kind: str, stage: str = "",
           closest: str = "", needed: str = "", by: str = "",
           job_id: str = "") -> Dict[str, Any]:
    request = (request or "").strip()
    if not request:
        raise UnmetError("request is empty: quote the operator's words")
    if kind not in KINDS:
        raise UnmetError(f"kind must be one of {', '.join(KINDS)}")
    entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "job_id": job_id or Path(job_dir).name, "stage": stage,
             "by": by, "request": request[:MAX_TEXT], "kind": kind,
             "closest": (closest or "")[:200],
             "needed": (needed or "")[:MAX_TEXT]}
    path = Path(job_dir) / FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def list_job(job_dir: Path) -> List[Dict[str, Any]]:
    path = Path(job_dir) / FILENAME
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue                     # a torn last line is not fatal
    return out


def list_all(root: Path, *, kind: Optional[str] = None,
             limit: int = 200) -> List[Dict[str, Any]]:
    """Every job's unmet requests, newest first."""
    entries: List[Dict[str, Any]] = []
    for path in Path(root).glob(f"*/{FILENAME}"):
        entries.extend(list_job(path.parent))
    if kind:
        entries = [e for e in entries if e.get("kind") == kind]
    entries.sort(key=lambda e: e.get("at", ""), reverse=True)
    return entries[:limit]


def summary(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    by_kind: Dict[str, int] = {}
    by_stage: Dict[str, int] = {}
    for e in entries:
        by_kind[e.get("kind", "?")] = by_kind.get(e.get("kind", "?"), 0) + 1
        by_stage[e.get("stage") or "?"] = by_stage.get(e.get("stage") or "?", 0) + 1
    return {"total": len(entries), "by_kind": by_kind, "by_stage": by_stage}
