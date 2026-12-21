"""Drops: new versions of a job's sources, and what changed (#125, PR 1).

A client sends a source that is 90% final, then 99%, then the rest. Each
new version is a *drop* of the same job, and only its difference should
cost work. This module stores drops and computes the difference; nothing
here calls a model or changes the job's strings; applying a confirmed
drop is `drop_apply` (PR 2).

A drop replaces the files it names. A file of the job that the drop does
not include is carried over as it is, so sending one updated file of
three does not retire the other two.

    jobs/<id>/drops/
        d01/manifest.json      the version the job was first ingested from
        d01/strings.json       (the baseline, written when d02 arrives)
        d02/files/...          the new version, as the client sent it
        d02/manifest.json      who, when, note, files and how each read
        d02/strings.json       its records, read exactly like ingest does
        d02/diff.json          the buckets (below), recomputed on correction
        d02/review.json        the review record (review.Review)

## Buckets (by key, as `po_compare` does for .po)

| bucket    | meaning                                                     |
|-----------|-------------------------------------------------------------|
| unchanged | same key, same text                                         |
| added     | a key the job has not seen                                  |
| changed   | same key, new text (or a hashed-key pair, below)            |
| removed   | a key the new version no longer has                         |
| returned  | a key removed by an earlier drop, back again                |
| renamed   | an old key gone and a new key with the identical text       |

Keys that are a hash of the text (gettext `po:` keys, #106) change when
the text does, so a removed and an added hashed key in the same place
(same location) whose texts are at least `PAIR_SIMILARITY` alike are
paired as **changed**. A person can correct any pairing on the review.
"""
from __future__ import annotations

import difflib
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .po_compare import word_diff
from .po_sanity import word_count
from .review import CONFIRMED, PENDING, Review, ReviewError
from .schemas import SourceBatch, SourceString

BUCKETS = ("added", "changed", "removed", "returned", "renamed", "unchanged")
#: Two hashed-key strings in one place this alike are one string edited.
PAIR_SIMILARITY = 0.8
#: Entries per bucket shown on the review.
SAMPLE = 12

_HASHED = re.compile(r"(^|::)po:[0-9a-f]{12}$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------- the diff

def _hashed(key: str) -> bool:
    return bool(_HASHED.search(key))


def _file_of(key: str) -> str:
    return key.split("::", 1)[0] if "::" in key else ""


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(a=a, b=b, autojunk=False).ratio()


def diff(old: Iterable[SourceString], new: Iterable[SourceString], *,
         retired: Optional[Dict[str, str]] = None,
         forced: Optional[Dict[str, Dict[str, Any]]] = None
         ) -> Dict[str, List[dict]]:
    """Every key of `old` and `new` in exactly one bucket.

    `retired`: key -> text of strings removed by earlier drops.
    `forced`: a person's corrections, by new key:
    {"pair_with": old_key, "as": "changed"|"renamed"} pairs two strings;
    {"as": "added"} unpairs a new key (its old one then counts removed).
    """
    old_by = {r.key: r for r in old}
    new_by = {r.key: r for r in new}
    retired = retired or {}
    forced = forced or {}
    out: Dict[str, List[dict]] = {b: [] for b in BUCKETS}

    def entry(r: SourceString, **extra) -> dict:
        return {"key": r.key, "text": r.text, "context": r.context,
                "words": word_count(r.text), **extra}

    def changed(r: SourceString, before: SourceString, *, paired=False):
        delta = word_diff(before.text, r.text)
        return entry(r, old_key=before.key if paired else None,
                     old_text=before.text,
                     similarity=round(similarity(before.text, r.text), 3),
                     delta_words=delta["added"] + delta["removed"])

    gone = [k for k in old_by if k not in new_by]
    fresh = [k for k in new_by if k not in old_by]
    used_old: set = set()
    paired_new: Dict[str, dict] = {}

    # 1. a person's pairings first
    for key, rule in forced.items():
        if key not in new_by or rule.get("as") == "added":
            continue
        old_key = rule.get("pair_with")
        if old_key in old_by and old_key not in new_by and old_key not in used_old:
            r, before = new_by[key], old_by[old_key]
            used_old.add(old_key)
            paired_new[key] = ({**entry(r, old_key=old_key)}
                               if rule.get("as") == "renamed" and r.text == before.text
                               else changed(r, before, paired=True))
            paired_new[key]["bucket"] = ("renamed" if rule.get("as") == "renamed"
                                         and r.text == before.text else "changed")
            paired_new[key]["by_person"] = True
    unpaired = {k for k, rule in forced.items() if rule.get("as") == "added"}

    # 2. identical text under a new key: renamed
    by_text: Dict[str, List[str]] = {}
    for k in gone:
        if k not in used_old:
            by_text.setdefault(old_by[k].text, []).append(k)
    for key in fresh:
        if key in paired_new or key in unpaired:
            continue
        candidates = by_text.get(new_by[key].text) or []
        if candidates and key not in retired:
            old_key = candidates.pop(0)
            used_old.add(old_key)
            paired_new[key] = {**entry(new_by[key], old_key=old_key),
                               "bucket": "renamed"}

    # 3. hashed keys edited in place: changed
    for key in fresh:
        if key in paired_new or key in unpaired or not _hashed(key):
            continue
        r = new_by[key]
        best, best_score = None, PAIR_SIMILARITY
        for old_key in gone:
            before = old_by[old_key]
            if (old_key in used_old or not _hashed(old_key)
                    or _file_of(old_key) != _file_of(key)
                    or (before.context or "") != (r.context or "")):
                continue
            score = similarity(before.text, r.text)
            if score >= best_score:
                best, best_score = old_key, score
        if best is not None:
            used_old.add(best)
            paired_new[key] = {**changed(r, old_by[best], paired=True),
                               "bucket": "changed"}

    for key, r in new_by.items():
        if key in paired_new:
            item = paired_new.pop(key)
            out[item.pop("bucket")].append(item)
        elif key in old_by:
            before = old_by[key]
            if before.text == r.text:
                out["unchanged"].append(entry(r))
            else:
                out["changed"].append(changed(r, before))
        elif key in retired:
            out["returned"].append(entry(r, old_text=retired[key]))
        else:
            out["added"].append(entry(r))
    for key in gone:
        if key not in used_old:
            out["removed"].append(entry(old_by[key]))
    return out


def summary(buckets: Dict[str, List[dict]]) -> Dict[str, Any]:
    counts = {b: len(buckets.get(b, [])) for b in BUCKETS}
    words = {
        "added": sum(e["words"] for e in buckets.get("added", [])),
        "changed": sum(e["words"] for e in buckets.get("changed", [])),
        "changed_delta": sum(e.get("delta_words") or 0
                             for e in buckets.get("changed", [])),
        "returned": sum(e["words"] for e in buckets.get("returned", [])),
    }
    return {"counts": counts, "words": words,
            # strings that need translation work in every target language
            "to_translate": counts["added"] + counts["changed"]
            + counts["returned"]}


# ------------------------------------------------------------- storage

def drops_dir(job) -> Path:
    return job.store.job_dir / "drops"


def _dir(job, n: int) -> Path:
    return drops_dir(job) / f"d{n:02d}"


def _read(path: Path, default=None):
    return (json.loads(path.read_text(encoding="utf-8"))
            if path.exists() else default)


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(path)


def numbers(job) -> List[int]:
    base = drops_dir(job)
    if not base.exists():
        return []
    return sorted(int(p.name[1:]) for p in base.iterdir()
                  if p.is_dir() and re.fullmatch(r"d\d+", p.name))


def review(job, n: int) -> Review:
    raw = _read(_dir(job, n) / "review.json")
    if raw is None:
        raise ReviewError(f"drop {n} has no review")
    return Review(**raw)


def _save_review(job, n: int, rec: Review) -> None:
    _write(_dir(job, n) / "review.json", rec.model_dump())


def open_drop(job) -> Optional[int]:
    """The drop waiting for review, if any (one at a time)."""
    for n in reversed(numbers(job)):
        path = _dir(job, n) / "review.json"
        if path.exists() and review(job, n).state == PENDING:
            return n
    return None


def current_strings(job) -> List[SourceString]:
    return job.store.read(1, "strings", SourceBatch).records


def _file_name(record: SourceString, only: Optional[str]) -> Optional[str]:
    if record.file_ref:
        return Path(record.file_ref).name
    return only


def carried(job, n: int) -> Tuple[List[SourceString], List[str]]:
    """The job's strings from files drop `n` does not include, kept as
    they are, and the names of those files."""
    manifest = _read(_dir(job, n) / "manifest.json", {})
    sent = {f["file"] for f in manifest.get("files", [])}
    names = [Path(p).name for p in job.control.get("source_files", [])]
    only = names[0] if len(names) == 1 else None
    kept = [r for r in current_strings(job)
            if (name := _file_name(r, only)) is not None and name not in sent]
    files = sorted({_file_name(r, only) for r in kept})
    return kept, files


def effective_records(job, n: int) -> List[SourceString]:
    """The job's strings once drop `n` applies: the drop's own records,
    then every string of a file it does not include."""
    own = _new_records(job, n)
    keys = {r.key for r in own}
    kept, _ = carried(job, n)
    return own + [r for r in kept if r.key not in keys]


def retired(job) -> Dict[str, str]:
    """Strings removed by applied drops (maintained by PR 2)."""
    return dict(job.control.get("retired_strings") or {})


def ensure_baseline(job) -> None:
    """Drop 1 is the version the job was ingested from."""
    if numbers(job):
        return
    names = [Path(p).name for p in job.control.get("source_files", [])]
    _write(_dir(job, 1) / "manifest.json", {
        "n": 1, "at": None, "by": None, "baseline": True,
        "note": "the version the job was first ingested from",
        "files": [{"file": name, "status": "ok"} for name in names]})
    _write(_dir(job, 1) / "strings.json",
           [r.model_dump() for r in current_strings(job)])


def files_dir(job, n: int) -> Path:
    return _dir(job, n) / "files"


def next_number(job) -> int:
    ensure_baseline(job)
    return (numbers(job) or [1])[-1] + 1


# ------------------------------------------------------------- reading

def read_files(job, paths: List[Path]) -> Tuple[List[SourceString],
                                                List[dict]]:
    """Read a drop's files exactly as ingest reads the job's sources: the
    same readers, the column mapping saved for a file of the same name,
    the intake script confirmed for the layout, and the same `file::key`
    naming when two files disagree. No model call: a file nothing can read
    is reported, not guessed."""
    from .ingest import ingest_any
    from .source_formats import namespaced
    saved = {Path(p).name: m for p, m in
             (job.control.get("source_mappings") or {}).items()}
    fallback = job._adapter_fallback(None, dry_run=True)
    lang = job._intake().source_lang
    groups, report = [], []
    names = [p.name for p in paths]
    for path in paths:
        try:
            found = ingest_any(path, fallback=fallback,
                               mapping=saved.get(path.name),
                               source_lang=lang)
            report.append({"file": path.name, "status": "ok",
                           "count": len(found), "error": None})
            label = path.name if names.count(path.name) == 1 else str(path)
            groups.append((label, found))
        except Exception as err:                        # noqa: BLE001
            report.append({"file": path.name, "status": "error", "count": 0,
                           "error": str(err)[:500]})
    records, _clashes = namespaced(groups)
    return records, report


# ------------------------------------------------------------- the flow

def receive(job, paths: List[Path], *, by: Optional[str],
            note: str = "", n: Optional[int] = None) -> int:
    """Store a new version of the job's sources and its diff, waiting for
    review. `paths` are already under `files_dir(job, n)`, `n` being the
    number `next_number` gave the caller (which saved the uploads there)."""
    if not job.store.exists(1, "strings"):
        raise ReviewError("the job has not read its sources yet: change the "
                          "files on Source files instead")
    if open_drop(job) is not None:
        raise ReviewError(f"drop {open_drop(job)} is still waiting for "
                          f"review; confirm or discard it first")
    n = n or next_number(job)
    records, report = read_files(job, paths)
    _write(_dir(job, n) / "manifest.json", {
        "n": n, "at": _now(), "by": by, "baseline": False,
        "note": note.strip()[:1000], "files": report})
    _write(_dir(job, n) / "strings.json", [r.model_dump() for r in records])
    rec = Review(kind="drop", created_by=by)
    _recompute(job, n, rec)
    return n


def _new_records(job, n: int) -> List[SourceString]:
    return [SourceString(**r) for r in _read(_dir(job, n) / "strings.json", [])]


def _forced(rec: Review) -> Dict[str, Dict[str, Any]]:
    forced: Dict[str, Dict[str, Any]] = {}
    for c in rec.corrections:
        for item in c.change.get("pairs", []):
            forced[item["key"]] = item
    return forced


def _recompute(job, n: int, rec: Review) -> None:
    manifest = _read(_dir(job, n) / "manifest.json", {})
    buckets = diff(current_strings(job), effective_records(job, n),
                   retired=retired(job), forced=_forced(rec))
    _write(_dir(job, n) / "diff.json", buckets)
    unread = [f["file"] for f in manifest.get("files", [])
              if f["status"] != "ok"]
    rec.blockers = ([f"{', '.join(unread)} could not be read"]
                    if unread else [])
    if not _new_records(job, n):
        rec.blockers.append("the new version has no strings")
    _save_review(job, n, rec)


def correct(job, n: int, *, by: Optional[str], note: str = "",
            pairs: Optional[List[Dict[str, Any]]] = None) -> None:
    """A person's correction: `pairs` re-pair strings (see `diff`), and
    the note says why. The diff is recomputed with every correction."""
    rec = review(job, n)
    for item in pairs or []:
        if not item.get("key") or item.get("as") not in (
                "changed", "renamed", "added"):
            raise ReviewError("each pair needs a key and as: changed, "
                              "renamed or added")
        if item["as"] != "added" and not item.get("pair_with"):
            raise ReviewError(f"{item['key']}: say which old key it pairs with")
    rec.correct(by=by, note=note, change={"pairs": pairs or []})
    _recompute(job, n, rec)


def confirm(job, n: int, *, by: Optional[str]) -> None:
    rec = review(job, n)
    # the job's strings cannot have moved since the review (one drop at a
    # time), but the comparison that gets applied is the one confirmed
    _recompute(job, n, rec)
    rec = review(job, n)
    if rec.blockers:
        raise ReviewError("; ".join(rec.blockers))
    rec.confirm(by=by)
    _save_review(job, n, rec)


def diff_of(job, n: int) -> Dict[str, List[dict]]:
    return _read(_dir(job, n) / "diff.json", {}) or {}


def applied(job, n: int) -> Optional[dict]:
    """What applying drop `n` did (drop_apply), or None."""
    return _read(_dir(job, n) / "applied.json", None)


def mark_applied(job, n: int, record: dict) -> None:
    _write(_dir(job, n) / "applied.json", record)


def waiting(job) -> Optional[int]:
    """The confirmed drop not applied yet, if any."""
    for n in numbers(job):
        if n == 1 or not (_dir(job, n) / "review.json").exists():
            continue
        if review(job, n).state == CONFIRMED and applied(job, n) is None:
            return n
    return None


def discard(job, n: int, *, by: Optional[str]) -> None:
    rec = review(job, n)
    rec.discard(by=by)
    _save_review(job, n, rec)


def remove_files(job, n: int) -> None:
    shutil.rmtree(files_dir(job, n), ignore_errors=True)


# ------------------------------------------------------------- views

def describe(job, n: int, *, sample: int = SAMPLE) -> Dict[str, Any]:
    manifest = _read(_dir(job, n) / "manifest.json", {})
    buckets = _read(_dir(job, n) / "diff.json", None)
    out = {"n": n, **{k: manifest.get(k) for k in
                      ("at", "by", "note", "baseline", "files")}}
    rec_path = _dir(job, n) / "review.json"
    out["review"] = (review(job, n).model_dump() if rec_path.exists()
                     else {"state": CONFIRMED})
    done = applied(job, n)
    out["applied"] = ({k: done.get(k) for k in
                       ("at", "by", "counts", "work_count")}
                      if done else None)
    if not manifest.get("baseline") and job.store.exists(1, "strings") \
            and not done:
        out["kept_files"] = carried(job, n)[1]
    if buckets is not None:
        out["summary"] = summary(buckets)
        out["samples"] = {b: buckets[b][:sample] for b in BUCKETS
                          if b != "unchanged"}
    return out


def overview(job) -> Dict[str, Any]:
    from . import drop_apply
    nums = numbers(job)
    queued = waiting(job)
    return {"drops": [describe(job, n, sample=0) for n in nums],
            "open": (describe(job, open_drop(job))
                     if open_drop(job) is not None else None),
            # one version at a time: the next is compared with the strings
            # the job has once this one applies
            "can_receive": job.store.exists(1, "strings")
            and open_drop(job) is None and queued is None,
            "waiting": ({"n": queued, "why": drop_apply.why_waiting(job)}
                        if queued is not None else None),
            "round": drop_apply.current(job)}


def bucket(job, n: int, name: str) -> List[dict]:
    """Every entry of one bucket (the review shows samples)."""
    if name not in BUCKETS:
        raise ReviewError(f"bucket is one of {', '.join(BUCKETS)}")
    return (_read(_dir(job, n) / "diff.json", {}) or {}).get(name, [])


# ------------------------------------------------------------- stable ids

def _registry_path(job) -> Path:
    return drops_dir(job) / "uids.json"


def registry(job) -> Dict[str, str]:
    """text -> uid for every text the job has had, retired ones too."""
    known: Dict[str, str] = dict(_read(_registry_path(job), {}) or {})
    if job.store.exists(1, "uniques"):
        for u in job.store.read(1, "uniques", SourceBatch).records:
            known.setdefault(u.text, u.key)
    return known


def save_registry(job, known: Dict[str, str]) -> None:
    _write(_registry_path(job), known)


def stable_uids(job, texts: Iterable[str]) -> Dict[str, str]:
    """text -> uid for a new version: a text the job has seen (even one
    retired since) keeps its uid; a new text gets the next free one. Ids
    follow text, not position, so a line inserted at the top of a file
    renumbers nothing."""
    known = registry(job)
    top = max((int(uid[1:]) for uid in known.values()
               if re.fullmatch(r"u\d+", uid)), default=-1)
    out: Dict[str, str] = {}
    width = 4
    for text in texts:
        if text in out:
            continue
        if text in known:
            out[text] = known[text]
        else:
            top += 1
            out[text] = f"u{top:0{width}d}"
    return out
