"""Source analysis review (#66): what CONTEXT decided about the source,
shown to a person who can correct it before the glossary is built.

CONTEXT labels every string's type (dialogue, ui, item_desc, ...) and
writes a style brief. Those decisions steer the glossary, translation
prompts, MTPE routing and LQA rubrics, and until now nobody saw them:
job-20261112-052e46d9 labelled all 539 strings "ui" and the first person
to notice was reading an LQA report that had checked 39 of them (#38).

This module:
- builds the report (`SourceReport`, stage 2 `source_report`): counts and
  examples per string type, how each label was decided, unclassified
  strings, length risks, placeholders and tags, duplicates, dialogue
  groups, per-file counts and the style brief;
- selects strings by filter for review;
- applies a person's corrections as HUMAN labels (confidence 1.0) in the
  stage-2 labels and every locale's run DB, logged in
  `label_corrections.json`. A re-classification never overwrites them.

The review is gate SA, between CONTEXT and the glossary (G1), on jobs that
opt in (`control["source_review"]["enabled"]`; web jobs do by default).
"""
from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from pydantic import Field

from .schemas import (Domain, DomainLabelItem, DomainLabels, PathRuleSwitch,
                      SourceBatch, StyleBrief, Strict)

EXAMPLES_PER_TYPE = 5
LONG_UI_CHARS = 40
NEAR_LIMIT_SHARE = 0.8
CORRECTIONS_FILE = "label_corrections.json"

_PLACEHOLDER_RES = {
    "{n}": re.compile(r"\{\d+\}"),
    "{name}": re.compile(r"\{[A-Za-z_][\w.]*\}"),
    "%s / %d": re.compile(r"%(?:\d+\$)?[-+ #0]*\d*(?:\.\d+)?[sdif]"),
    "line break": re.compile(r"\\n|\n"),
}
_TAG_RE = re.compile(r"</?([A-Za-z][\w-]*)[^>]*>")


class SourceReport(Strict):
    total_records: int
    unique_strings: int
    by_type: Dict[str, int] = Field(default_factory=dict)
    examples: Dict[str, List[Dict[str, Any]]] = Field(default_factory=dict)
    by_source: Dict[str, int] = Field(default_factory=dict)
    unclassified: int = 0
    human_corrected: int = 0
    by_file: Dict[str, int] = Field(default_factory=dict)
    max_len_set: int = 0
    near_limit: List[Dict[str, Any]] = Field(default_factory=list)
    long_ui: List[Dict[str, Any]] = Field(default_factory=list)
    placeholders: Dict[str, int] = Field(default_factory=dict)
    tags: Dict[str, int] = Field(default_factory=dict)
    dialogue_groups: int = 0
    largest_group: int = 0
    style_brief: Optional[StyleBrief] = None
    #: Path rules dropped for this project, so their strings were
    #: classified by the AI, and why (#165; DomainLabels.switched_to_ai).
    switched_to_ai: List[Dict[str, Any]] = Field(default_factory=list)
    generated_at: str = ""


# ------------------------------------------------------------- strings

def strings(job) -> List[Dict[str, Any]]:
    """One row per unique string: uid, first key, key count, text, type,
    how it was decided, confidence, file, engine location, max length."""
    uniques = job._uniques()
    records = job.store.read(1, "strings", SourceBatch).records
    by_key = {}
    for record in records:
        by_key.setdefault(record.key, record)
    labels = {}
    if job.store.exists(2, "domain_labels"):
        labels = {i.key: i for i in
                  job.store.read(2, "domain_labels", DomainLabels).items}
    out = []
    for u in uniques:
        first = by_key.get(u.keys[0]) if u.keys else None
        label = labels.get(u.uid)
        limits = [by_key[k].max_len for k in u.keys
                  if k in by_key and by_key[k].max_len]
        out.append({
            "uid": u.uid, "key": u.keys[0] if u.keys else "",
            "keys": len(u.keys), "text": u.text,
            "type": label.domain.value if label else None,
            "source": (label.source or "unknown") if label else None,
            "confidence": label.confidence if label else None,
            "note": label.note if label else None,
            "file": _file_name(first.file_ref) if first else None,
            "location": first.context if first else None,
            "max_len": min(limits) if limits else None,
        })
    return out


def _file_name(ref: Optional[str]) -> Optional[str]:
    if not ref:
        return None
    return ref.replace("\\", "/").rsplit("/", 1)[-1]


def select(rows: Iterable[Dict[str, Any]], *, type: Optional[str] = None,
           source: Optional[str] = None, key_prefix: Optional[str] = None,
           file: Optional[str] = None, q: Optional[str] = None,
           uids: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """Rows matching every given filter (case-insensitive text search over
    text, key and location)."""
    wanted = set(uids) if uids is not None else None
    needle = (q or "").strip().lower()
    out = []
    for row in rows:
        if wanted is not None and row["uid"] not in wanted:
            continue
        if type and row["type"] != type:
            continue
        if source and row["source"] != source:
            continue
        if key_prefix and not row["key"].startswith(key_prefix):
            continue
        if file and row["file"] != file:
            continue
        if needle and needle not in " ".join(
                str(row[f] or "") for f in ("text", "key", "location")
        ).lower():
            continue
        out.append(row)
    return out


# -------------------------------------------------------------- report

def build_report(job) -> SourceReport:
    rows = strings(job)
    records = job.store.read(1, "strings", SourceBatch).records
    by_type = Counter(r["type"] or "unlabelled" for r in rows)
    by_source = Counter(r["source"] or "unlabelled" for r in rows)
    examples: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        bucket = examples.setdefault(row["type"] or "unlabelled", [])
        if len(bucket) < EXAMPLES_PER_TYPE:
            bucket.append({k: row[k] for k in ("uid", "key", "text",
                                                "source", "location")})
    placeholders: Counter = Counter()
    tags: Counter = Counter()
    for row in rows:
        for name, pattern in _PLACEHOLDER_RES.items():
            placeholders[name] += len(pattern.findall(row["text"]))
        tags.update(m.lower() for m in _TAG_RE.findall(row["text"]))
    near = [{"uid": r["uid"], "key": r["key"], "text": r["text"],
             "max_len": r["max_len"], "length": len(r["text"])}
            for r in rows if r["max_len"]
            and len(r["text"]) >= NEAR_LIMIT_SHARE * r["max_len"]]
    long_ui = [{"uid": r["uid"], "key": r["key"], "text": r["text"],
                "length": len(r["text"])}
               for r in rows if r["type"] == Domain.UI.value
               and len(r["text"]) > LONG_UI_CHARS]
    groups: Counter = Counter()
    locales = job._intake().target_locales
    if locales:
        # dialogue groups (ingest.dedup → grouping.py) live in the run DB
        for seg in job._run_db(locales[0]).all_segments():
            if seg.get("group_id"):
                groups[seg["group_id"]] += 1
    brief = (job.store.read(2, "style_brief", StyleBrief)
             if job.store.exists(2, "style_brief") else None)
    return SourceReport(
        switched_to_ai=[s.model_dump(mode="json") for s in switched(job)],
        total_records=len(records), unique_strings=len(rows),
        by_type=dict(by_type.most_common()), examples=examples,
        by_source=dict(by_source.most_common()),
        unclassified=by_source.get("fallback", 0),
        human_corrected=by_source.get("human", 0),
        by_file=dict(Counter(r["file"] or "?" for r in rows).most_common()),
        max_len_set=sum(1 for r in rows if r["max_len"]),
        near_limit=sorted(near, key=lambda x: -x["length"])[:50],
        long_ui=sorted(long_ui, key=lambda x: -x["length"])[:50],
        placeholders={k: v for k, v in placeholders.items() if v},
        tags=dict(tags.most_common(20)),
        dialogue_groups=len(groups),
        largest_group=max(groups.values(), default=0),
        style_brief=brief,
        generated_at=datetime.now(timezone.utc).isoformat(
            timespec="seconds"))


#: A batch of AI labels this uniform is suspect (55 of 55 "ui" on help
#: text was the live case).
UNIFORM_MIN_LABELS = 20
UNIFORM_SHARE = 0.9


def switched(job) -> List[PathRuleSwitch]:
    """The path rules CONTEXT dropped for this job (#165)."""
    try:
        if not job.store.exists(2, "domain_labels"):
            return []
        return job.store.read(2, "domain_labels",
                              DomainLabels).switched_to_ai
    except Exception:                               # noqa: BLE001
        return []


def switch_lines(job) -> List[str]:
    """One line per dropped path rule, with examples: for the SA gate,
    the chat's job facts and run reports, so the agent can say why the AI
    classified strings a folder would have typed."""
    from .classify import describe_switch
    out = []
    for entry in switched(job):
        line = describe_switch(entry.model_dump(mode="json"))
        if entry.examples:
            line += " Examples: " + "; ".join(
                f"“{e[:60]}{'…' if len(e) > 60 else ''}”"
                for e in entry.examples) + "."
        out.append(line)
    return out


def label_warnings(job, *, switches: bool = True) -> List[str]:
    """What looks wrong with the labels, for the SA gate and the Source
    analysis page: path rules dropped for the project (#165, unless
    `switches=False`), nearly all AI labels one type, or prose labelled
    ui."""
    out: List[str] = switch_lines(job) if switches else []
    try:
        rows = strings(job)
    except Exception:                               # noqa: BLE001
        return out
    ai = [r for r in rows if r["source"] == "llm"]
    if len(ai) >= UNIFORM_MIN_LABELS:
        top, n = Counter(r["type"] for r in ai).most_common(1)[0]
        if n / len(ai) >= UNIFORM_SHARE:
            out.append(f"The AI gave {n} of its {len(ai)} labels the type "
                       f"{top}; check a sample (filter by type {top}) and "
                       f"set the right types or re-classify.")
    from .classify import looks_like_prose
    prose = [r for r in ai if r["type"] == Domain.UI.value
             and looks_like_prose(r["text"])]
    if prose:
        out.append(f"{len(prose)} string(s) labelled ui read like sentences "
                   f"or paragraphs (help, tutorial or description text?); "
                   f"check them under Long UI strings.")
    return out


def refresh_report(job) -> SourceReport:
    report = build_report(job)
    job.store.write(2, "source_report", report,
                    produced_by="code:source-analysis@1")
    return report


# --------------------------------------------------------- corrections

def relabel(job, uids: Iterable[str], domain: str, *, by: Optional[str],
            note: str = "") -> int:
    """Set these strings' type as a person decided it: a human label
    (source "human", confidence 1.0) in the stage-2 labels and in every
    locale's run DB. Returns how many labels changed."""
    target = Domain(domain)
    wanted = set(uids)
    labels = job.store.read(2, "domain_labels", DomainLabels)
    changed: List[str] = []
    items = []
    for item in labels.items:
        if item.key in wanted and not (item.domain == target
                                       and item.source == "human"):
            item = DomainLabelItem(key=item.key, domain=target,
                                   confidence=1.0, source="human")
            changed.append(item.key)
        items.append(item)
    if not changed:
        return 0
    job.store.write(2, "domain_labels",
                    labels.model_copy(update={"items": items}),
                    produced_by=f"human:{by or 'anonymous'}")
    for locale in job._intake().target_locales:
        run_db = job._run_db(locale)
        for uid in changed:
            run_db.label(uid, target, 1.0)
    log_path = job.store.stage_dir(2) / CORRECTIONS_FILE
    log = (json.loads(log_path.read_text(encoding="utf-8"))
           if log_path.exists() else [])
    log.append({"at": datetime.now(timezone.utc).isoformat(
                    timespec="seconds"),
                "by": by, "type": target.value, "count": len(changed),
                "uids": changed, "note": note.strip()[:500]})
    log_path.write_text(json.dumps(log, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    refresh_report(job)
    return len(changed)


def keep_human_labels(old: DomainLabels, fresh: DomainLabels) -> DomainLabels:
    """A re-classification never overwrites a person's correction."""
    human = {i.key: i for i in old.items if i.source == "human"}
    return fresh.model_copy(update={
        "items": [human.get(i.key, i) for i in fresh.items]})


def corrections(job) -> List[dict]:
    path = job.store.stage_dir(2) / CORRECTIONS_FILE
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def reclassify_uids(job, uids: Iterable[str], provider, *,
                    by: Optional[str] = None,
                    include_human: bool = False) -> Dict[str, int]:
    """Ask the AI to classify just these strings again (#91, Source
    analysis "Re-classify with AI"). Every other label is kept, and a
    person's correction too unless `include_human`. The previous labels
    are kept as `domain_labels.<stamp>`; the change is logged with the
    corrections. Returns {asked, relabelled, still_unclassified, kept}."""
    from .classify import classify_batch
    labels = job.store.read(2, "domain_labels", DomainLabels)
    by_uid = {i.key: i for i in labels.items}
    wanted = [u for u in uids if u in by_uid
              and (include_human or by_uid[u].source != "human")]
    kept = len([u for u in uids if u in by_uid]) - len(wanted)
    if not wanted:
        return {"asked": 0, "relabelled": 0, "still_unclassified": 0,
                "kept": kept}
    texts = {u.uid: u for u in job._uniques_with_context()}
    # Straight to the AI: these are strings a person wants re-judged, so
    # the location/key rules that labelled them before are not re-applied;
    # the AI still sees each string's location.
    fresh = classify_batch([(u, texts[u].text, texts[u].context or "")
                            for u in wanted if u in texts],
                           provider=provider, rules=False)
    changed = []
    for uid in wanted:
        label = fresh.get(uid)
        if label is None or label.source == "fallback":
            continue
        by_uid[uid] = DomainLabelItem(key=uid, domain=label.domain,
                                      confidence=label.confidence,
                                      source=label.source, note=label.note)
        changed.append(uid)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    job.store.write(2, f"domain_labels.{stamp}", labels,
                    produced_by="code:reclassify@1 (previous labels)")
    job.store.write(2, "domain_labels",
                    labels.model_copy(update={
                        "items": [by_uid[i.key] for i in labels.items]}),
                    produced_by=f"agent:domain-classifier@1 for {by or 'anonymous'}")
    for locale in job._intake().target_locales:
        run_db = job._run_db(locale)
        for uid in changed:
            item = by_uid[uid]
            run_db.label(uid, item.domain, item.confidence)
    log_path = job.store.stage_dir(2) / CORRECTIONS_FILE
    log = (json.loads(log_path.read_text(encoding="utf-8"))
           if log_path.exists() else [])
    log.append({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "by": by, "type": "AI re-classification",
                "count": len(changed), "uids": changed,
                "note": f"asked {len(wanted)}, "
                        f"{len(wanted) - len(changed)} still unclassified"})
    log_path.write_text(json.dumps(log, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    if job.store.exists(1, "strings"):
        refresh_report(job)
    return {"asked": len(wanted), "relabelled": len(changed),
            "still_unclassified": len(wanted) - len(changed), "kept": kept}
