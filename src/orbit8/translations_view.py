"""Read-only views of a job's translations: its glossary terms (any
version) and its translated strings, for a page that only shows them.

Nothing here writes: no session, no lock, no artifact. Post-editing is
where they change; this is where they are read — searched, filtered and
checked against the glossary.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List, Optional

from . import glossary_flags
from .gate_checks import glossary_breaches, term_in_text
from .glossary_versions import frozen_path, latest_version
from .pe import source as pe_source

MAX_LIMIT = 500


class ViewError(ValueError):
    """Nothing to show yet, or a bad request; the message says why."""


def glossary_terms(job, locale: str, version: Optional[int] = None
                   ) -> Dict[str, Any]:
    """Every term of a glossary version (default: the one in use — the
    newest frozen version, else the staged glossary before G1)."""
    import json
    s3 = job.store.stage_dir(3)
    newest = latest_version(s3, locale)
    if version is not None:
        path = frozen_path(s3, locale, version)
        if not path.exists():
            raise ViewError(f"there is no glossary v{version} for {locale}")
        terms = json.loads(path.read_text(encoding="utf-8")).get(
            "payload", {}).get("terms", {})
        which = f"v{version}"
    else:
        terms, which = pe_source.glossary_terms(job.store.job_dir, locale)
        if terms is None:
            raise ViewError(f"no glossary for {locale} yet")
    flags = Counter(f["term"].lower() for f in
                    glossary_flags.load(job, locale=locale, status="open"))
    rows = [{
        "term": term,
        "translation": (entry.get("translation") or "").strip(),
        "type": entry.get("type") or "other",
        "locked": bool(entry.get("locked")),
        "source": entry.get("source") or None,
        "notes": entry.get("notes") or None,
        "context": entry.get("context_sample") or None,
        "open_flags": flags.get(term.lower(), 0),
    } for term, entry in terms.items()]
    rows.sort(key=lambda r: r["term"])
    return {"locale": locale, "which": which, "newest": newest,
            "in_use": version is None or version == newest,
            "count": len(rows), "terms": rows}


def strings(job, locale: str, *, q: str = "", status: str = "",
            resolution: str = "", has_findings: bool = False,
            breaks_glossary: bool = False, term: str = "",
            offset: int = 0, limit: int = 100) -> Dict[str, Any]:
    """The job's strings in `locale`, in file order, filtered and paged.

    Each carries how its translation came about (`prior`, as the
    post-editor shows it), its LQA findings, and the locked terms it does
    not follow (`breaches`: term → wanted rendering), judged as the gate
    judges. `counts` are over all strings, so filters can show totals."""
    if not job.store.run_db_path(locale).exists():
        raise ViewError(f"nothing translated for {locale} yet")
    rows = job._run_db(locale).all_segments()
    rows.sort(key=lambda r: (r["seq"] is None, r["seq"] or 0, r["uid"]))
    glossary = job._glossary(locale)
    cfg = job._gate_config(locale, glossary) if glossary else None
    priors = pe_source.priors(job.store.job_dir, locale, "sentence")
    flags = Counter(f["uid"] for f in
                    glossary_flags.load(job, locale=locale, status="open"))
    counts = {"status": Counter(r["status"] for r in rows),
              "resolution": Counter(r["resolution"] or "none" for r in rows)}
    needle = q.strip().lower()
    out: List[dict] = []
    breaking = 0
    for r in rows:
        target = r["target"] or ""
        breaches = (glossary_breaches(r["text"], target, cfg)
                    if cfg and target else {})
        breaking += bool(breaches)
        if status and r["status"] != status:
            continue
        if resolution and (r["resolution"] or "none") != resolution:
            continue
        if has_findings and not r["findings"]:
            continue
        if breaks_glossary and not breaches:
            continue
        if term and not term_in_text(term, r["text"]):
            continue
        if needle and needle not in r["text"].lower() \
                and needle not in target.lower() \
                and not any(needle in k.lower() for k in r["keys"]):
            continue
        prior, detail = priors.get(r["uid"], ("", None))
        out.append({
            "uid": r["uid"], "keys": r["keys"], "source": r["text"],
            "target": r["target"], "status": r["status"],
            "resolution": r["resolution"], "domain": r["domain"],
            "context": r["context"], "prior": prior or None,
            "prior_detail": detail,
            "findings": [{"bug_type": f.bug_type.value,
                          "severity": f.severity.value,
                          "message": f.message} for f in r["findings"]],
            "breaches": breaches, "open_flags": flags.get(r["uid"], 0),
        })
    offset = max(0, offset)
    limit = max(1, min(limit, MAX_LIMIT))
    return {"locale": locale, "total": len(out), "offset": offset,
            "limit": limit, "all": len(rows), "breaking": breaking,
            "counts": {k: dict(v) for k, v in counts.items()},
            "glossary": glossary is not None,
            "items": out[offset:offset + limit]}
