"""Durable chat history, one shared conversation per job.

The orchestrator keeps its conversation in memory, and sessions expire
after an hour and vanish on every deploy — so a refresh, a teammate
opening the job, or a restart showed an empty assistant. This log is the
durable record: `jobs/<id>/chat/history.jsonl`, append-only, one JSON
object per message, each labelled with who sent it.

It is also how a NEW session picks up where the old one left off: the
tail is replayed into the orchestrator's history, so "yes, do that" after
a restart still refers to something.
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

HISTORY_DIR = "chat"
HISTORY_FILE = "history.jsonl"
#: Messages replayed into a fresh orchestrator session. The context
#: assembler budgets them anyway; this only bounds the file read.
REPLAY_MESSAGES = 20

_lock = threading.Lock()


def history_path(job_dir: Path) -> Path:
    return Path(job_dir) / HISTORY_DIR / HISTORY_FILE


def append(job_dir: Path, *, role: str, content: str,
           operator: Optional[str] = None, **extra: Any) -> Dict[str, Any]:
    """Record one message. `role` is user | assistant | error."""
    entry = {"id": uuid.uuid4().hex,
             "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "role": role, "operator": operator, "content": content,
             **{k: v for k, v in extra.items() if v is not None}}
    path = history_path(job_dir)
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def read(job_dir: Path, *, limit: Optional[int] = None) -> List[Dict]:
    """Oldest first. A torn last line (crash mid-write) is skipped, not
    fatal — the rest of the conversation is still worth showing."""
    path = history_path(job_dir)
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and "role" in entry:
            entries.append(entry)
    return entries[-limit:] if limit else entries


def replay(job_dir: Path) -> List[tuple]:
    """The tail as orchestrator history: ("operator", text) / ("orbit8",
    text). Errors are left out — they are not something the assistant
    said."""
    out = []
    for entry in read(job_dir, limit=REPLAY_MESSAGES):
        if entry["role"] == "user":
            out.append(("operator", user_text(entry)))
        elif entry["role"] == "assistant":
            out.append(("orbit8", assistant_text(entry)))
    return out


# The text alone loses what the buttons did. Without these marks a model
# reading back "Yes, do it." and its own "waiting for your confirmation"
# concluded, after the action had run, that it was still waiting
# (2026-11-18).
def user_text(entry: Dict) -> str:
    text = entry.get("content", "")
    return f"[pressed Confirm] {text}" if entry.get("confirm") else text


def assistant_text(entry: Dict) -> str:
    text = entry.get("content", "")
    for action in entry.get("actions") or []:
        text += (f"\n[ran: {action.get('tool')} — "
                 f"{str(action.get('summary', ''))[:160]}]")
    pending = entry.get("pending")
    if pending:
        text += (f"\n[a Confirm button was shown for: "
                 f"{pending.get('description', pending.get('tool'))} — "
                 f"it lasts only until the next message]")
    return text
