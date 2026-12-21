"""Run LQA again on a locale (#80): any time after translation, on the
post-edited text or everything, always ending in a bug report.

The pipeline runs LQA once, right after translation. Live case #38 shows
why that is not enough: LQA reviewed 39 of 539 strings, post-editing then
changed 184 of the rest, and nothing ever reviewed them or produced a
client bug report. A project manager needs to say "check what the
post-editors delivered" without rewinding any approval.

A re-run therefore:
- optionally re-classifies domains first (#38's classifier), so strings
  stuck on "ui, 0.5" get the right review rubric;
- reviews the chosen strings with every tier (full scan), whatever their
  status, and writes a NEW LQA attempt, keeping the earlier ones;
- never changes a string's status or an approval (no requeue): the
  findings are in the report and the bug report, and the PM decides;
- always writes the client bug report xlsx and the summary, also when
  there are no findings, stating how many strings were checked of how
  many.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Callable, Dict, Iterable, Optional

from . import lqa_rules
from .gate_checks import GateConfig
from .graphs.lqa import LQAConfig, LQAContext, run_lqa_stage
from .memory import RunDB, TranslationMemory
from .controller import POST_EDITED
from .graphs.context import ClassificationFailed
from .progress import current
from .schemas import DomainLabels, MTPEReason

#: A re-classification that leaves more than this share unclassified
#: stops the re-run (#89), as CONTEXT does (#38).
MAX_UNCLASSIFIED_SHARE = 0.5

#: What each scope reviews.
SCOPES = {
    "post-edited": "strings a post-editor confirmed or changed",
    "pe": "every string that went to post-editing (done or not)",
    "all": "every translated string",
    "version": "the new, changed and returned strings of this version of "
               "the sources",
}
_PE_RESOLUTIONS = {POST_EDITED, MTPEReason.DOMAIN_POLICY.value,
                   MTPEReason.LOW_CONFIDENCE.value, MTPEReason.FAILURE.value,
                   MTPEReason.SOURCE_CHANGED.value}


def scope_uids(run_db: RunDB, scope: str,
               job=None) -> Optional[frozenset]:
    """The uids a scope covers (None = no restriction). `version` needs
    the job: the strings its current version of the sources works on."""
    if scope not in SCOPES:
        raise ValueError(f"unknown scope {scope!r} "
                         f"(one of: {', '.join(SCOPES)})")
    if scope == "all":
        return None
    if scope == "version":
        from .drop_apply import work_uids
        work = work_uids(job) if job is not None else None
        if work is None:
            raise ValueError("this job is on the first version of its "
                             "sources; use scope 'all'")
        return frozenset(r["uid"] for r in run_db.all_segments()
                         if r["uid"] in work)
    rows = run_db.all_segments()
    wanted = {POST_EDITED} if scope == "post-edited" else _PE_RESOLUTIONS
    return frozenset(r["uid"] for r in rows if r["resolution"] in wanted)


def reclassify(job, provider, *, on_progress=None) -> Dict[str, int]:
    """Classify the job's strings again and relabel every locale's run DB.
    The previous labels are kept as `domain_labels.<utc stamp>` in s2.
    Returns counts per label source."""
    from .graphs.context import classify_uniques
    from .source_analysis import keep_human_labels
    uniques = job._uniques_with_context()
    labels, fingerprint = classify_uniques(uniques, provider=provider,
                                           on_progress=on_progress)
    unclassified = sum(1 for i in labels.items if i.source == "fallback")
    if (provider is not None and labels.items
            and unclassified / len(labels.items) > MAX_UNCLASSIFIED_SHARE):
        # #89: the same stop CONTEXT has had since #38. Carrying on would
        # review most strings with the wrong rubric and look like success.
        # Nothing is written, so the job keeps its previous labels.
        raise ClassificationFailed(
            f"{unclassified} of {len(labels.items)} strings could not be "
            f"classified (the AI calls failed). The previous labels are "
            f"unchanged; try again, or run without re-classifying.")
    if job.store.exists(2, "domain_labels"):
        old = job.store.read(2, "domain_labels", DomainLabels)
        # a person's correction (#66) outranks any re-classification
        labels = keep_human_labels(old, labels)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        job.store.write(2, f"domain_labels.{stamp}", old,
                        produced_by="code:lqa-rerun@1 (previous labels)")
    job.store.write(2, "domain_labels", labels,
                    produced_by=("agent:domain-classifier@1"
                                 if fingerprint else "code:classify-rules@1"),
                    model_fingerprint=fingerprint)
    for locale in job._intake().target_locales:
        run_db = job._run_db(locale)
        for item in labels.items:
            run_db.label(item.key, item.domain, item.confidence)
    counts: Dict[str, int] = {}
    for item in labels.items:
        counts[item.source or "unknown"] = counts.get(item.source or "unknown", 0) + 1
    return counts


def rerun_lqa(job, locale: str, *, scope: str = "post-edited",
              reclassify_first: bool = False, provider=None,
              uids: Optional[Iterable[str]] = None,
              by: Optional[str] = None,
              on_progress: Optional[Callable[[str, dict], None]] = None,
              today: Optional[str] = None) -> dict:
    """Run LQA again for one locale. `provider` None = deterministic tiers
    only (T1 + T2, no model). Returns what was done and where the files
    are."""
    from .bug_report import (build_suggestions, deliverable_slug,
                             write_bug_report_xlsx, write_tech_summary)
    from .outputs import record_outputs

    intake = job._intake()
    if locale not in intake.target_locales:
        raise ValueError(f"{locale!r} is not a target locale of this job "
                         f"({', '.join(intake.target_locales)})")
    run_db = job._run_db(locale)
    if not any((r.get("target") or "").strip()
               for r in run_db.all_segments()):
        raise ValueError(f"{locale} has no translations yet; LQA runs "
                         f"after translation")

    live = current()
    live.plan((["Re-classify"] if reclassify_first else [])
              + ["LQA review", "Bug report"])
    if reclassify_first:
        live.phase("Re-classify")
    classified = (reclassify(job, provider, on_progress=on_progress)
                  if reclassify_first else None)
    only = frozenset(uids) if uids is not None else None
    uids = scope_uids(run_db, scope, job)
    if only is not None:
        # #91: just these strings (a gap being fixed), within the scope
        uids = only if uids is None else (uids & only)
    if uids is not None and not uids:
        raise ValueError(f"no {locale} strings match scope {scope!r} "
                         f"({SCOPES[scope]})")

    glossary = job._glossary(locale)
    cfg = LQAConfig(
        game=intake.game, source_lang=intake.source_lang, locale=locale,
        deterministic_only=provider is None, client_lang=intake.client_lang,
        full_scan=True, requeue=False,
        scope_statuses=("accepted", "mtpe", "flagged"), uids=uids,
        gate=job._gate_config(locale, glossary))
    ctx = LQAContext(provider=provider, cfg=cfg, run_db=run_db,
                     tm=TranslationMemory(job.store.tm_path()),
                     glossary=glossary, style_brief=job._style_or_none(),
                     tenant=job._tenant(), on_progress=on_progress,
                     rules=lqa_rules.active(job, locale))
    live.phase("LQA review")
    report = run_lqa_stage(ctx, job.job_id)
    live.phase("Bug report")
    attempt = job.store.new_attempt(5)
    # Every scope includes the post-edited strings, so this run is the
    # review the post-editing write-back was waiting for (#85).
    pending_post_edit = locale in job.post_edit_lqa_pending()
    job.store.write(5, f"lqa_report.{locale}", report,
                    produced_by=f"code:lqa-rerun@1 scope={scope}"
                                + (f" by={by}" if by else ""),
                    attempt=attempt)

    from .graphs.lqa import record_coverage
    coverage = record_coverage(run_db, cfg, report, attempt)
    if pending_post_edit:
        job.post_edit_lqa_done(locale, attempt)

    suggestions = {}
    if provider is not None and report.items:
        suggestions = build_suggestions(
            provider, report.items, game=intake.game,
            source_lang=intake.source_lang, locale=locale,
            glossary=glossary, style_brief=job._style_or_none())
    project_root = job.store.root.resolve().parent
    stamp = today or date.today().strftime("%Y%m%d")
    out_dir = project_root / "30-deliverables" / f"{stamp}-lqa-report"
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = deliverable_slug(intake.game)
    tag = f".attempt{attempt:02d}"
    xlsx = out_dir / f"{slug}_Bug_Report_{locale}{tag}.xlsx"
    summary = out_dir / f"{slug}_LQA_Summary_{locale}{tag}.md"
    rows = write_bug_report_xlsx(report, xlsx, suggestions=suggestions,
                                 game=intake.game)
    write_tech_summary(report, summary, game=intake.game,
                       suggestions_count=len(suggestions))
    record_outputs(job.store.job_dir, [xlsx, summary], tool="lqa_rerun",
                   locale=locale)
    return {
        "locale": locale, "scope": scope, "attempt": attempt,
        "checked": report.checked, "segments_total": report.segments_total,
        "flagged_strings": report.flagged_strings,
        "findings_total": report.findings_total,
        "by_severity": report.by_severity, "block_ship": report.block_ship,
        "deterministic_only": provider is None, "coverage": coverage,
        "reclassified": classified, "bug_rows": rows,
        "xlsx": str(xlsx), "summary": str(summary)}
