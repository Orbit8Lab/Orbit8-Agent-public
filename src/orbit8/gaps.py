"""Gaps: strings a step was meant to handle and didn't (#91).

A step can skip strings quietly: an AI batch fails and its strings keep
the fallback label, an LQA batch fails and its strings get only the
mechanical checks, a post-editor changes text LQA already reviewed. One
live job lost 80 of 539 strings to the fallback label this way, and the
only remedy was re-running everything.

`compute(job)` lists each gap with a count, the reason when known and
the action that fixes it. `fix_uids(job, kind, locale)` returns exactly
the strings a fix should touch, so the fix never re-does work that is
already right. `stage_facts(job)` summarises each stage for the job
page's stage drawer.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from .schemas import DomainLabels, LQAReport, MTPEReason

#: kind -> (stage it belongs to, what it means, the fix's button label)
KINDS: Dict[str, Dict[str, str]] = {
    "unclassified": {
        "stage": "CONTEXT",
        "label": "strings could not be classified (treated as UI)",
        "fix": "Re-classify with AI"},
    "untranslated": {
        "stage": "PRODUCTION",
        "label": "strings have no translation yet",
        "fix": "Resume translation"},
    "lqa_unreviewed": {
        "stage": "LQA",
        "label": "strings were not reviewed by the LQA AI (mechanical checks only)",
        "fix": "Review with LQA"},
    "lqa_stale": {
        "stage": "LQA",
        "label": "strings changed after LQA reviewed them",
        "fix": "Review again"},
    "pe_skipped": {
        "stage": "FLAGGED",
        "label": "strings sent to post-editing were accepted at G3 unedited",
        "fix": "Open a post-editing session"},
}
CLASSIFY_BATCH = 40
LQA_BATCH = 20
SAMPLE = 5
_PE_REASONS = {MTPEReason.DOMAIN_POLICY.value, MTPEReason.LOW_CONFIDENCE.value,
               MTPEReason.FAILURE.value, MTPEReason.SOURCE_CHANGED.value}


def _labels(job) -> Optional[DomainLabels]:
    if not job.store.exists(2, "domain_labels"):
        return None
    return job.store.read(2, "domain_labels", DomainLabels)


def _latest_report(job, locale: str) -> Optional[LQAReport]:
    attempt = job.store.find_attempt(5, f"lqa_report.{locale}")
    if attempt is None:
        return None
    return job.store.read(5, f"lqa_report.{locale}", LQAReport,
                          attempt=attempt)


def _translated(rows: List[dict]) -> List[dict]:
    return [r for r in rows if r["status"] in ("accepted", "mtpe", "flagged")
            and (r.get("target") or "").strip()]


def _last_write_back(job) -> str:
    folder = job.store.job_dir / "post-edits"
    stamps = [p.name.split("-", 1)[0] for p in folder.glob("*.json")] \
        if folder.exists() else []
    return max(stamps, default="")


def _backfill(job, locale: str, run_db) -> None:
    """Jobs from before per-string tracking: if the newest LQA report
    reviewed every translated string with no failed AI batch, and nothing
    was written back after it, record that coverage once. Anything less
    certain stays unknown, which shows as a gap."""
    coverage = run_db.lqa_coverage()
    if any(c["state"] for c in coverage.values()):
        return
    attempt = job.store.find_attempt(5, f"lqa_report.{locale}")
    report = _latest_report(job, locale)
    if report is None or report.t3_errors:
        return
    rows = _translated(run_db.all_segments())
    if not rows or report.checked < len(rows):
        return
    # `produced_at` lives on the artifact envelope, not the payload
    path = job.store.stage_dir(5, attempt) / f"lqa_report.{locale}.json"
    try:
        made = json.loads(path.read_text(encoding="utf-8")).get("produced_at")
    except (OSError, ValueError):
        return
    last = _last_write_back(job)          # e.g. 20261114T083945Z
    if last and made and made.replace("-", "").replace(":", "")[:15] < last[:15]:
        return
    run_db.mark_lqa([r["uid"] for r in rows], attempt=attempt,
                    state="reviewed")


def fix_uids(job, kind: str, locale: Optional[str] = None) -> List[str]:
    """The strings a fix for this gap must touch."""
    if kind not in KINDS:
        raise ValueError(f"unknown gap {kind!r} (one of {', '.join(KINDS)})")
    if kind == "unclassified":
        labels = _labels(job)
        return sorted(i.key for i in (labels.items if labels else [])
                      if i.source == "fallback"
                      or (i.source is None and i.confidence <= 0.5))
    if not locale:
        raise ValueError("this gap is per language: pass `locale`")
    run_db = job._run_db(locale)
    rows = run_db.all_segments()
    if kind == "untranslated":
        if not job.store.find_attempt(4, f"run_summary.production.{locale}"):
            return []
        return [r["uid"] for r in rows if r["status"] == "pending"]
    if kind == "pe_skipped":
        if not job.approved("G3"):
            return []
        return [r["uid"] for r in rows if r["status"] == "accepted"
                and r["resolution"] in _PE_REASONS]
    if _latest_report(job, locale) is None:
        return []
    _backfill(job, locale, run_db)
    coverage = run_db.lqa_coverage()
    translated = _translated(rows)
    if kind == "lqa_unreviewed":
        return [r["uid"] for r in translated
                if coverage[r["uid"]]["state"] in (None, "mechanical_only")]
    return [r["uid"] for r in translated                      # lqa_stale
            if coverage[r["uid"]]["state"] == "reviewed"
            and coverage[r["uid"]]["hash"] != coverage[r["uid"]]["current_hash"]]


def _reason(job, kind: str, locale: Optional[str]) -> Optional[str]:
    if kind == "lqa_unreviewed" and locale:
        report = _latest_report(job, locale)
        if report and report.t3_errors:
            return (f"{len(report.t3_errors)} AI review batch(es) failed: "
                    f"{report.t3_errors[0].get('error', '')[:120]}")
    if kind == "unclassified":
        return "the AI classifier failed for these, or nothing identified them"
    return None


def _ai_calls(kind: str, count: int) -> Optional[int]:
    if kind == "unclassified":
        return -(-count // CLASSIFY_BATCH)
    if kind in ("lqa_unreviewed", "lqa_stale"):
        return -(-count // LQA_BATCH)
    return None


def compute(job) -> List[Dict[str, Any]]:
    """Every open gap, job-wide first, then per language."""
    out: List[Dict[str, Any]] = []
    try:
        locales = job._intake().target_locales
    except Exception:
        return out

    def add(kind: str, locale: Optional[str]) -> None:
        try:
            uids = fix_uids(job, kind, locale)
        except Exception:                      # a gap must never 500 the page
            return
        if not uids:
            return
        meta = KINDS[kind]
        texts = []
        if locale:
            run_db = job._run_db(locale)
            texts = [(run_db.get(u) or {}).get("text", "") for u in uids[:SAMPLE]]
        out.append({"kind": kind, "stage": meta["stage"], "locale": locale,
                    "count": len(uids), "label": meta["label"],
                    "fix": meta["fix"], "reason": _reason(job, kind, locale),
                    "ai_calls": _ai_calls(kind, len(uids)),
                    "sample": texts})

    if job.store.exists(1, "strings"):
        add("unclassified", None)
    for locale in locales:
        for kind in ("untranslated", "lqa_unreviewed", "lqa_stale",
                     "pe_skipped"):
            add(kind, locale)
    return out


def stage_facts(job) -> Dict[str, Dict[str, Any]]:
    """A few numbers per stage for the stage drawer."""
    facts: Dict[str, Dict[str, Any]] = {}
    labels = _labels(job)
    if labels:
        by_source: Dict[str, int] = {}
        by_type: Dict[str, int] = {}
        for item in labels.items:
            by_source[item.source or "unknown"] = by_source.get(
                item.source or "unknown", 0) + 1
            by_type[item.domain.value] = by_type.get(item.domain.value, 0) + 1
        facts["CONTEXT"] = {"strings": len(labels.items),
                            "by_source": by_source, "by_type": by_type,
                            "review": job.control.get("source_review"),
                            # #165: path rules dropped, and why
                            "switched_to_ai": [
                                s.model_dump(mode="json")
                                for s in labels.switched_to_ai]}
    try:
        locales = job._intake().target_locales
    except Exception:
        locales = []
    lqa: Dict[str, Any] = {}
    production: Dict[str, Any] = {}
    from . import drop_apply
    rnd = drop_apply.current(job)
    work = drop_apply.work_uids(job)
    for locale in locales:
        report = _latest_report(job, locale)
        if report is not None:
            attempt = job.store.find_attempt(5, f"lqa_report.{locale}")
            # #125: a later version's LQA covers its own strings; say how
            # many of those there are, not only the whole file's
            version_total = (sum(
                1 for r in job._run_db(locale).all_segments()
                if r["uid"] in work and (r.get("target") or "").strip())
                if rnd and work is not None and attempt is not None
                and attempt >= rnd["s5_from"] else None)
            lqa[locale] = {
                "version": rnd["n"] if version_total is not None else None,
                "version_total": version_total,
                "attempt": attempt,
                "checked": report.checked,
                "segments_total": report.segments_total,
                "findings": report.findings_total,
                "flagged_strings": report.flagged_strings,
                "by_severity": report.by_severity,
                "block_ship": report.block_ship,
                "ai_batches_failed": len(report.t3_errors),
                # strings the AI tier actually reviewed (per-string record)
                "ai_reviewed": sum(
                    1 for c in job._run_db(locale).lqa_coverage().values()
                    if c["state"] == "reviewed")}
        try:
            counts = job._run_db(locale).counts()
        except Exception:
            counts = {}
        if counts:
            production[locale] = counts
    if lqa:
        facts["LQA"] = {"locales": lqa}
    if production:
        facts["PRODUCTION"] = {"locales": production}
    return facts
