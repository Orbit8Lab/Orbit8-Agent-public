"""Applying a confirmed drop: the pipeline runs again for the difference
only (#125, PR 2).

A drop (drops.py) is a new version of the job's sources, compared and
confirmed by a person. Applying it is the INGEST step of a new *round*:

1. **Snapshot** the job (`snapshots/drop-dNN-<utc>/`, as rewind.py does
   for gates), so undoing a version (PR 5) has something to return to.
2. **Strings.** The version's strings become the job's (`s1`). Unique
   strings keep their ids by text (`drops.stable_uids`), retired ones
   included, so a string that comes back gets its old id and translation.
3. **Run databases**, per language:
   - a kept string stays as it is; its keys and place are updated;
   - a removed string is *retired*: moved, whole, to `retired_segments`
     (memory.RunDB), so it is never delivered, counted or reviewed;
   - a returned string comes back from there, translation and all;
   - a new string is `pending`; one that is a changed string remembers
     the translation and resolution its old text had (`previous_target`).
4. **Round.** Every gate after G0 is cleared (the old approvals move to
   `control["rounds"]`) and the outputs those gates checked move to
   `drops/dNN/previous/`. The drop review stands in for G0, so the market
   analysis is not run again, and the marketing kit is kept.

Then `Job.derive` walks the usual path, each step on the delta:
classification of the new strings, the source analysis review (SA), term
extraction from the new strings with the locked glossary carried over
(G1, shown even with no new terms), the pilot (G2) and production on the
pending strings, LQA on the delta (G3), the test plan (G4) and the full,
current file delivered (G5); retired strings are left out.

On the delta (PR 3): a changed string is revised from its old translation
(the translate prompt shows the old source and translation); one a person
had post-edited goes back to post-editing (`source_changed`); LQA's
consistency tier compares the delta with every string of the file; G3,
post-editing and LQA re-runs have a `version` scope; and the chat's run
reports say how far the version is (`progress_line`).

A confirmed drop applies once the current version's translations are
reviewed (G3 approved); before that it waits, and the job says so.
"""
from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from . import drops as dr
from .schemas import (Domain, DomainLabelItem, DomainLabels, IngestReport,
                      SourceBatch, SourceString, UniqueString)

#: Gates a round goes through again. G0 (scope, market analysis) stays:
#: the drop review is its place in a round.
ROUND_GATES = ("SA", "G1", "G2", "G3", "G4", "G5")
#: The gate that must be approved before a confirmed drop applies.
APPLY_AFTER = "G3"

#: Outputs a round makes again for its delta (relative to the job folder,
#: glob patterns). They move to drops/dNN/previous/, never deleted.
ROUND_OUTPUTS = ("s2/source_report.json", "s3/glossary_delta.json",
                 "s3/health.*.json", "s3/t1.*.staged.json",
                 "s3/glossary_review.xlsx", "s6/test_plan.*.json",
                 "s7/manifest.json", "s7/translated.*.jsonl")


class DropNotReady(ValueError):
    """A confirmed drop cannot be applied yet; the message says why."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------- state

def current(job) -> Optional[dict]:
    """The round in progress (a drop applied), or None in the first one."""
    return job.control.get("drop_round")


def work_uids(job) -> Optional[frozenset]:
    """The strings this round works on, or None outside a round."""
    rnd = current(job)
    if not rnd:
        return None
    done = dr.applied(job, rnd["n"]) or {}
    return frozenset(done.get("work") or [])


def new_uids(job) -> Optional[frozenset]:
    """The strings this round must translate (new, not returned)."""
    rnd = current(job)
    if not rnd:
        return None
    done = dr.applied(job, rnd["n"]) or {}
    return frozenset(done.get("new") or [])


def why_waiting(job) -> Optional[str]:
    """Why the confirmed drop has not applied, or None when it can."""
    if dr.waiting(job) is None:
        return None
    if not job.approved(APPLY_AFTER):
        rnd = current(job)
        version = f"version {rnd['n']}" if rnd else "the current version"
        return (f"it applies once {version} of the sources has its "
                f"translations reviewed ({APPLY_AFTER} approved)")
    return None


def ready(job) -> Optional[int]:
    """The confirmed drop to apply now, or None."""
    n = dr.waiting(job)
    if n is None or why_waiting(job):
        return None
    return n


# ------------------------------------------------------------- apply

def _snapshot(job, n: int) -> Path:
    from .rewind import SNAPSHOTS_DIR, _copy_state, _stamp, _unique
    import json
    job_dir = job.store.job_dir
    folder = _unique(job_dir / SNAPSHOTS_DIR / f"drop-d{n:02d}-{_stamp()}")
    folder.mkdir(parents=True)
    state = _copy_state(job_dir, folder)
    (folder / "snapshot.json").write_text(json.dumps(
        {"drop": n, "at": _now(), "control": job.control, **state},
        ensure_ascii=False, indent=2), encoding="utf-8")
    return folder


def _uniques(job, records: List[SourceString]) -> List[UniqueString]:
    """dedup, with ids that follow text (drops.stable_uids)."""
    from .ingest import dedup
    found = dedup(records)
    ids = dr.stable_uids(job, [u.text for u in found])
    context: Dict[str, str] = {}
    for r in records:
        if r.context and r.text not in context:
            context[r.text] = r.context
    return [u.model_copy(update={"uid": ids[u.text],
                                 "context": context.get(u.text)})
            for u in found]


def _write_strings(job, records: List[SourceString],
                   uniques: List[UniqueString]) -> None:
    from .grouping import group_stats
    store = job.store
    store.write(1, "strings", SourceBatch(records=records),
                produced_by="code:drop-apply@1")
    store.write(1, "uniques", SourceBatch(records=[
        SourceString(key=u.uid, text=u.text, context="\x1f".join(u.keys))
        for u in uniques]), produced_by="code:drop-apply@1")
    per_file: Dict[str, int] = {}
    for r in records:
        per_file[r.file_ref or "?"] = per_file.get(r.file_ref or "?", 0) + 1
    store.write(1, "ingest_report", IngestReport(
        total_records=len(records), unique_strings=len(uniques),
        total_chars=sum(len(u.text) for u in uniques),
        dedup_ratio=round(1 - len(uniques) / len(records), 4)
        if records else 0.0,
        per_file=per_file, grouping=group_stats([r.key for r in records]),
        key_clashes=[]), produced_by="code:drop-apply@1")


def _archive_outputs(job, n: int) -> List[str]:
    job_dir = job.store.job_dir
    dest = dr.drops_dir(job) / f"d{n:02d}" / "previous"
    moved = []
    for pattern in ROUND_OUTPUTS:
        for path in sorted(job_dir.glob(pattern)):
            rel = path.relative_to(job_dir)
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(target))
            moved.append(rel.as_posix())
    return moved


def _source_files(job, n: int) -> List[str]:
    """The job's source files once drop `n` applies: a file it sent
    replaces the one of the same name; a new name is added."""
    sent = [p for p in sorted(dr.files_dir(job, n).rglob("*")) if p.is_file()]
    by_name = {p.name: str(p) for p in sent}
    out = []
    for path in job.control.get("source_files", []):
        out.append(by_name.pop(Path(path).name, path))
    return out + list(by_name.values())


def apply(job, n: int, *, by: Optional[str] = None) -> dict:
    """Apply confirmed drop `n` (see the module doc). Returns the record
    written to drops/dNN/applied.json."""
    from .review import CONFIRMED
    if dr.review(job, n).state != CONFIRMED:
        raise DropNotReady(f"drop {n} is not confirmed")
    if dr.applied(job, n) is not None:
        raise DropNotReady(f"drop {n} is already applied")
    if why_waiting(job):
        raise DropNotReady(f"drop {n} cannot apply yet: {why_waiting(job)}")

    snapshot = _snapshot(job, n)
    buckets = dr.diff_of(job, n)
    records = dr.effective_records(job, n)
    if not records:
        raise DropNotReady(f"drop {n} has no strings")
    old_uniques = {u.uid: u for u in job._uniques()}
    old_uid_of = {u.text: u.uid for u in old_uniques.values()}
    uniques = _uniques(job, records)
    keep = {u.uid for u in uniques}

    # a changed string's new text -> its old text's uid
    previous_of: Dict[str, str] = {}
    for entry in buckets.get("changed", []):
        old = old_uid_of.get(entry.get("old_text"))
        if old and entry["text"] not in old_uid_of:
            previous_of[entry["text"]] = old

    new: List[str] = []
    returned: List[str] = []
    retired: List[str] = []
    at = _now()
    for locale in job._intake().target_locales:
        db = job._run_db(locale)
        rows = {r["uid"]: r for r in db.all_segments()}
        gone = [uid for uid in rows if uid not in keep]
        db.retire(gone, drop=n, at=at)
        for u in uniques:
            if u.uid in rows:
                db.place(u)
            elif db.restore(u.uid):
                db.place(u)
                if u.uid not in returned:
                    returned.append(u.uid)
            else:
                db.seed([u])
                before = rows.get(previous_of.get(u.text, ""))
                if before is not None:
                    db.set_previous(u.uid, before.get("target"),
                                    before.get("resolution"),
                                    before.get("text"))
                    # a starting point until classification runs
                    db.label(u.uid, Domain(before["domain"]),
                             before["confidence"])
                if u.uid not in new:
                    new.append(u.uid)
        for uid in gone:
            if uid not in retired:
                retired.append(uid)

    _write_strings(job, records, uniques)
    known = dr.registry(job)
    for uid, u in old_uniques.items():
        known.setdefault(u.text, uid)
    for u in uniques:
        known[u.text] = u.uid
    dr.save_registry(job, known)

    archived = _archive_outputs(job, n)
    s4 = job.store.new_attempt(4)
    s5 = job.store.new_attempt(5)

    control = job.control
    rounds = control.setdefault("rounds", [])
    previous_round = control.get("drop_round") or {"n": 1}
    rounds.append({**previous_round, "ended_at": at, "approvals": {
        g: a for g, a in control["approvals"].items() if g in ROUND_GATES}})
    control["approvals"] = {g: a for g, a in control["approvals"].items()
                            if g not in ROUND_GATES}
    retired_keys = dict(control.get("retired_strings") or {})
    for entry in buckets.get("removed", []):
        retired_keys[entry["key"]] = entry["text"]
    for entry in buckets.get("returned", []):
        retired_keys.pop(entry["key"], None)
    control["retired_strings"] = retired_keys
    control["source_files"] = _source_files(job, n)
    control["drop_round"] = {"n": n, "applied_at": at, "by": by,
                             "s4_attempt": s4, "s5_from": s5,
                             "classified": None}
    job.store.save_control(control)

    uid_of = {u.text: u.uid for u in uniques}
    counts = {b: len(buckets.get(b, [])) for b in dr.BUCKETS}
    record = {"at": at, "by": by, "snapshot": snapshot.name,
              "counts": counts, "new": new, "returned": returned,
              "retired": retired, "work": new + returned,
              "work_count": len(new) + len(returned),
              # new uid -> the uid of the text it changed from
              "previous": {uid_of[t]: old for t, old in previous_of.items()},
              "archived": archived}
    dr.mark_applied(job, n, record)
    return record


# ------------------------------------------------------------- steps

def classify(job, provider) -> Dict[str, int]:
    """Label the round's new strings (returned ones keep their labels):
    every locale's run DB and the stage-2 labels."""
    from .graphs.context import classify_uniques
    rnd = current(job)
    wanted = new_uids(job) or frozenset()
    uniques = [u for u in job._uniques_with_context() if u.uid in wanted]
    keep_uids = [u.uid for u in job._uniques()]
    previous = (job.store.read(2, "domain_labels", DomainLabels)
                if job.store.exists(2, "domain_labels") else None)
    # #165: the folder rules are judged on the whole project, and a rule
    # dropped for an earlier version stays dropped
    keep = set(keep_uids)
    others = (previous.model_copy(update={"items": [
        i for i in previous.items if i.key in keep]}) if previous else None)
    labels, _fingerprint = (classify_uniques(uniques, provider=provider,
                                             others=others)
                            if uniques else (DomainLabels(
                                items=[], switched_to_ai=(
                                    previous.switched_to_ai
                                    if previous else [])), None))
    fresh = {i.key: i for i in labels.items}
    for locale in job._intake().target_locales:
        db = job._run_db(locale)
        for item in labels.items:
            db.label(item.key, item.domain, item.confidence)
    # the labels of the strings the job has now: kept ones as they were,
    # new ones just decided, returned ones from their run-DB row
    old = {i.key: i for i in (previous.items if previous else [])}
    first = job._run_db(job._intake().target_locales[0])
    items = []
    for uid in keep_uids:
        if uid in fresh:
            items.append(fresh[uid])
        elif uid in old:
            items.append(old[uid])
        elif (row := first.get(uid)) is not None:
            items.append(DomainLabelItem(key=uid, domain=Domain(row["domain"]),
                                         confidence=row["confidence"],
                                         source=None))
    # #165: the path rules dropped before, merged with this version's
    job.store.write(2, "domain_labels",
                    DomainLabels(items=items,
                                 switched_to_ai=labels.switched_to_ai),
                    produced_by=f"agent:domain-classifier@1 (version "
                                f"{rnd['n']})")
    control = job.control
    control["drop_round"]["classified"] = _now()
    job.store.save_control(control)
    if job.source_review_enabled():
        from .source_analysis import refresh_report
        refresh_report(job)
    # #172: the new and changed strings' source problems
    from .source_checks import run_for_job
    run_for_job(job, provider, uids=wanted)
    return {"classified": len(labels.items)}


def carried_terms(job, locale: str) -> Dict[str, dict]:
    """The locked glossary a round starts from, each term marked."""
    from .glossary_versions import load_latest
    version, terms = load_latest(job.store.stage_dir(3), locale)
    return {term: {**entry, "carried_from": f"v{version}"}
            for term, entry in terms.items()}


def summary_line(job) -> Optional[str]:
    """'Source version 2: 3 new, 1 returned, 2 retired' for job facts."""
    rnd = current(job)
    if not rnd:
        return None
    done = dr.applied(job, rnd["n"]) or {}
    return (f"source version {rnd['n']} (applied {rnd['applied_at'][:10]}): "
            f"{len(done.get('new') or [])} new or changed strings to "
            f"translate, {len(done.get('returned') or [])} returned, "
            f"{len(done.get('retired') or [])} retired; every gate after "
            f"G0 runs again for them")


def progress_line(job) -> Optional[str]:
    """Where this round is, for the chat's run reports (#122):
    'Source version 2 (2 new, 1 changed, 1 removed). en: 3 of 3
    translated, 1 to post-edit, LQA 2 findings.' None outside a round."""
    rnd = current(job)
    if not rnd:
        return None
    done = dr.applied(job, rnd["n"]) or {}
    counts = done.get("counts") or {}
    what = ", ".join(f"{counts[b]} {label}" for b, label in (
        ("added", "new"), ("changed", "changed"), ("returned", "back"),
        ("removed", "removed")) if counts.get(b))
    work = frozenset(done.get("work") or [])
    parts = []
    for locale in job._intake().target_locales:
        if not job.store.run_db_path(locale).exists():
            continue
        rows = [r for r in job._run_db(locale).all_segments()
                if r["uid"] in work]
        if not rows:
            continue
        translated = sum(1 for r in rows if r["status"] != "pending")
        to_pe = sum(1 for r in rows if r["status"] in ("mtpe", "flagged"))
        line = f"{locale}: {translated} of {len(rows)} translated"
        if to_pe:
            line += f", {to_pe} to post-edit"
        attempt = job.store.find_attempt(5, f"lqa_report.{locale}")
        report = (job._latest_lqa_report(locale)
                  if attempt is not None and attempt >= rnd["s5_from"]
                  else None)
        if report is not None:
            line += f", LQA {report.findings_total} finding" + (
                "" if report.findings_total == 1 else "s")
        parts.append(line)
    head = f"Source version {rnd['n']}" + (f" ({what})" if what else "")
    return head + (". " + "; ".join(parts) + "." if parts else ".")
