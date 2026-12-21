"""Glossary memory (#166): the glossary a client approved in one job,
carried into their next job of the same game.

A glossary is only remembered once a person has ratified it — G1 approved,
or a post-editing glossary session approved into a new version — so this
is not the automatic learning the tenant memory forbids (memory.py
`TenantMemory`): it is the client's own signed-off terminology, kept where
the next job can find it.

On the next job's glossary step (ASSET) the remembered terms are merged
into the staged glossary with a clear order of authority:

    terms extracted by the AI  <  glossary memory  <  this job's client files

and each remembered term is tagged with where it came from. A client file
that now disagrees with the remembered rendering wins, and G1 says so.

In a later version of a job's sources (#125) the job's own locked glossary
is carried into the round, and memory never replaces a carried term: the
memory may hold another job of the game, approved later or earlier with a
rendering this job has since corrected (瘟疫点 "Plague Node" turned back
into "Plague Point" in v2, live).

Stored per organization, game and language:
``<jobs root>/tenants/<org>/glossaries/<game>/<locale>.json``.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .safe_names import is_locale, safe_filename_part

MEMORY_DIR = "glossaries"
TAG = "glossary memory"


def _path(job, locale: str) -> Optional[Path]:
    tenant = (job.control.get("tenant_id") or "").strip()
    game = " ".join((job._intake().game or "").split()).lower()
    name = safe_filename_part(game)
    if not tenant or not name or name != game or not is_locale(locale):
        return None                       # no organization or no game name
    return job._tenant().dir / MEMORY_DIR / name / f"{locale}.json"


def remember(job, locale: str, payload: dict, version: int) -> Optional[Path]:
    """Keep this approved glossary for the client's next job of the game."""
    path = _path(job, locale)
    if path is None or not payload.get("terms"):
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "game": job._intake().game, "locale": locale, "job_id": job.job_id,
        "version": version,
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "terms": payload.get("terms", {}),
        "forbidden": payload.get("forbidden", [])},
        ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def recall(job, locale: str) -> Optional[dict]:
    """The glossary remembered for this job's organization and game, unless
    it is this job's own (a re-run must not feed a job its own output)."""
    path = _path(job, locale)
    if path is None or not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return None if data.get("job_id") == job.job_id else data


def tag(memory: dict) -> str:
    return f"{TAG} {memory.get('job_id')} v{memory.get('version')}"


def merge(t1: Dict[str, dict], memory: Optional[dict]
          ) -> Tuple[Dict[str, dict], int]:
    """`t1` with the remembered terms in: a remembered term replaces the
    same word proposed by extraction (any capitalization), and never a
    term a client file put there or one carried over from this job's own
    locked glossary (`carried_from`). Returns (terms, how many came in)."""
    if not memory:
        return t1, 0
    merged = dict(t1)
    source = tag(memory)
    count = 0
    for term, entry in (memory.get("terms") or {}).items():
        if not (entry.get("translation") or "").strip():
            continue
        same = [k for k in merged if k.lower() == term.lower()]
        if any(str(merged[k].get("source", "")).startswith(
                "client glossary ") or merged[k].get("carried_from")
               for k in same):
            continue
        for k in same:
            del merged[k]
        merged[term] = {**entry, "source": source}
        count += 1
    return merged, count


def disagreements(before: Dict[str, dict], after: Dict[str, dict]
                  ) -> List[dict]:
    """Remembered terms a client file has since replaced with a different
    rendering: [{term, remembered, now, file}]."""
    out = []
    lower_after = {k.lower(): (k, v) for k, v in after.items()}
    for term, entry in before.items():
        if not str(entry.get("source", "")).startswith(TAG):
            continue
        hit = lower_after.get(term.lower())
        if hit is None:
            continue
        _, now = hit
        if (str(now.get("source", "")).startswith("client glossary ")
                and (now.get("translation") or "").strip()
                != (entry.get("translation") or "").strip()):
            out.append({"term": term, "remembered": entry.get("translation"),
                        "now": now.get("translation"),
                        "file": str(now["source"])[len("client glossary "):],
                        "from": entry.get("source")})
    return out
