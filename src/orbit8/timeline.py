"""A job's timeline: every step it ran, when, how long, who approved it,
and its outputs as they were (#72 step 1, #125 PR 4). Read-only.

## The step log

`Job.next_step` and every background task (LQA again, gap fixes) run
inside `recording`. One step is one line of `steps/log.jsonl`:

    {"n": 12, "version": 2, "kind": "step", "phase": "PRODUCTION",
     "action": "full translate loop", "target": "en",
     "started_at": ..., "finished_at": ..., "seconds": 41.2,
     "status": "done" | "error", "error": ...,
     "outputs": [{"path": "s4/attempt-03/run_summary.production.en.json",
                  "bytes": 2048, "sha256": ..., "change": "new",
                  "copy": true}],
     "removed": [...], "databases": ["runs/en.db"]}

The step's outputs are the job's files (stage folders, exports, post-edit
records; not databases or snapshots) that are new or changed when it ends.
Each is copied to `steps/NNNN/<path>`, so a later step that rewrites it,
or a new source version that moves it, leaves the step's copy as it was.
Databases are only named. Their rows as of a gate are in the gate
snapshots (rewind.py).

Recording never breaks a step: a failure to scan or copy is logged and
the step runs as it would have.

## Jobs from before the log

A file written before the log began is placed by its modification time
in the version and stage it belongs to, as one *inferred* step with no
duration. Its download is the file as it is now: stage files are written
once, so that is how the step left it.

## The timeline

`timeline(job)` gives one lane per source version (#125). Each lane has
the ten stages with their runs, the gate approved at the end of the stage
and any undone approvals, plus the job's progress per language.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

log = logging.getLogger(__name__)

STEPS_DIR = "steps"
LOG_NAME = "log.jsonl"
PHASES = ("INTAKE", "INGEST", "CONTEXT", "ASSET", "PILOT", "PRODUCTION",
          "LQA", "FLAGGED", "TESTING", "RELEASE")
#: The stage each gate closes.
GATE_PHASE = {"G0": "INTAKE", "SA": "CONTEXT", "G1": "ASSET", "G2": "PILOT",
              "G3": "FLAGGED", "G4": "TESTING", "G5": "RELEASE"}
#: Top-level folders that are not a step's outputs: databases, copies the
#: job keeps of itself, the chat. (outputs._SKIP_DIRS, plus the log.)
SKIP_DIRS = {"runs", "smoke", "assets", "chat-traces", "chat",
             "glossary-imports", "snapshots", "revoked", "rewound",
             STEPS_DIR}
SKIP_NAMES = {"job.json", "outputs.json", "post_edit_lqa.json", ".DS_Store"}
SKIP_SUFFIXES = {".db", ".db-wal", ".db-shm", ".lock", ".tmp"}
#: Outputs larger than this are named but not copied.
MAX_COPY_BYTES = 64 * 1024 * 1024
MAX_ERROR_CHARS = 500


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(
        timespec="seconds")


def _ts(at: Optional[str]) -> Optional[float]:
    if not at:
        return None
    try:
        value = datetime.fromisoformat(at.replace("Z", "+00:00"))
    except ValueError:
        try:                                  # 20261118T101500Z
            value = datetime.strptime(at, "%Y%m%dT%H%M%SZ").replace(
                tzinfo=timezone.utc)
        except ValueError:
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _steps_dir(job) -> Path:
    return job.store.job_dir / STEPS_DIR


# ------------------------------------------------------------- scanning

def _listable(name: str) -> bool:
    return (name not in SKIP_NAMES and not name.startswith(".")
            and Path(name).suffix.lower() not in SKIP_SUFFIXES)


def scan(job_dir: Path) -> Dict[str, Tuple[int, int]]:
    """Every output file of the job: path relative to it -> (size,
    mtime_ns). Skipped folders are pruned, not walked."""
    out: Dict[str, Tuple[int, int]] = {}
    if not job_dir.is_dir():
        return out
    for root, dirs, files in os.walk(job_dir):
        here = Path(root)
        if here == job_dir:
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if not _listable(name):
                continue
            path = here / name
            try:
                st = path.stat()
            except OSError:
                continue
            out[path.relative_to(job_dir).as_posix()] = (st.st_size,
                                                         st.st_mtime_ns)
    return out


def _databases(job_dir: Path) -> Dict[str, int]:
    """Each database's newest write (the .db or its WAL)."""
    out: Dict[str, int] = {}
    for folder, pattern in (("runs", "*.db"), ("assets", "*.db")):
        for db in sorted((job_dir / folder).glob(pattern)):
            stamps = []
            for path in (db, db.with_name(db.name + "-wal")):
                try:
                    stamps.append(path.stat().st_mtime_ns)
                except OSError:
                    pass
            if stamps:
                out[db.relative_to(job_dir).as_posix()] = max(stamps)
    return out


def phase_of(rel: str) -> Optional[str]:
    """The stage a job file belongs to, by where it lives."""
    parts = rel.split("/")
    if parts[0] == "drops" and len(parts) > 3 and parts[2] == "previous":
        parts = parts[3:]                     # a version's archived outputs
    head, name = parts[0], parts[-1]
    if head == "post-edits":
        return "FLAGGED"
    if len(head) == 2 and head[0] == "s" and head[1].isdigit():
        stage = int(head[1])
        if stage == 4:
            if name.startswith("mtpe_queue."):
                return "FLAGGED"
            if name.startswith("run_summary.pilot."):
                return "PILOT"
            return "PRODUCTION"
        return {0: "INTAKE", 1: "INGEST", 2: "CONTEXT", 3: "ASSET",
                5: "LQA", 6: "TESTING", 7: "RELEASE"}.get(stage)
    return None


# ------------------------------------------------------------ recording

def _claim(job) -> Tuple[int, Path]:
    """The next step number and its folder, claimed exclusively."""
    root = _steps_dir(job)
    root.mkdir(parents=True, exist_ok=True)
    taken = [int(p.name) for p in root.iterdir() if p.name.isdigit()]
    n = max(taken, default=0) + 1
    while True:
        try:
            folder = root / f"{n:04d}"
            folder.mkdir()
            return n, folder
        except FileExistsError:
            n += 1


def _version(job) -> int:
    try:
        return int((job.control.get("drop_round") or {}).get("n") or 1)
    except Exception:                                 # noqa: BLE001
        return 1


def _finish(job, rec: dict, before: dict, dbs_before: dict, n: int,
            folder: Path) -> None:
    job_dir = job.store.job_dir
    after = scan(job_dir)
    outputs = []
    for rel, (size, mtime) in sorted(after.items()):
        old = before.get(rel)
        if old == (size, mtime):
            continue
        src = job_dir / rel
        entry = {"path": rel, "bytes": size,
                 "change": "new" if old is None else "changed",
                 "copy": False}
        try:
            entry["sha256"] = _sha(src)
            if size <= MAX_COPY_BYTES:
                dest = folder / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
                entry["copy"] = True
        except OSError as err:
            log.warning("step %s: could not keep %s: %s", n, rel, err)
        outputs.append(entry)
    dbs = _databases(job_dir)
    rec.update(
        n=n, version=_version(job), outputs=outputs,
        removed=sorted(set(before) - set(after)),
        databases=sorted(db for db, at in dbs.items()
                         if dbs_before.get(db) != at))
    if rec.get("phase") is None:              # a task: where it wrote
        phases = [p for p in (phase_of(o["path"]) for o in outputs) if p]
        rec["phase"] = (max(set(phases), key=phases.count) if phases
                        else rec.pop("fallback_phase", None))
    rec.pop("fallback_phase", None)
    with (_steps_dir(job) / LOG_NAME).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


@contextmanager
def recording(job, *, phase: Optional[str], action: str,
              target: Optional[str] = None, kind: str = "step",
              by: Optional[str] = None,
              fallback_phase: Optional[str] = None) -> Iterator[dict]:
    """Run a step and log it (see the module doc). `phase=None` (a task)
    takes the stage its outputs belong to, else `fallback_phase`."""
    from .progress import current
    rec: dict = {"kind": kind, "phase": phase, "action": action,
                 "target": target, "by": by, "started_at": _now(),
                 "fallback_phase": fallback_phase}
    try:
        n, folder = _claim(job)
        before = scan(job.store.job_dir)
        dbs_before = _databases(job.store.job_dir)
    except Exception:                                 # noqa: BLE001
        log.exception("job %s: could not scan before a step", job.job_id)
        before = None
    if before is not None:
        try:
            # The state this step starts from, for "go back to here" (#72).
            from .step_rewind import checkpoint
            checkpoint(job, folder)
        except Exception:                             # noqa: BLE001
            log.exception("job %s: could not checkpoint step %s",
                          job.job_id, n)
    usage = current().usage()
    t0 = time.monotonic()
    try:
        yield rec
        rec["status"] = "done"
    except BaseException as err:
        rec["status"] = "error"
        rec["error"] = f"{type(err).__name__}: {err}"[:MAX_ERROR_CHARS]
        raise
    finally:
        rec["finished_at"] = _now()
        rec["seconds"] = round(time.monotonic() - t0, 1)
        spent = current().usage()
        if usage is not None and spent is not None:
            rec["ai_calls"] = int(spent["calls"] - usage["calls"])
            rec["ai_tokens"] = int(spent["tokens"] - usage["tokens"])
        if before is not None:
            try:
                _finish(job, rec, before, dbs_before, n, folder)
            except Exception:                         # noqa: BLE001
                log.exception("job %s: could not log a step", job.job_id)


def steps(job) -> List[dict]:
    path = _steps_dir(job) / LOG_NAME
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue                          # a torn last line
    return out


def output_copy(job, n: int, rel: str) -> Optional[Path]:
    """Step `n`'s copy of `rel`, or None. Only paths the step logged."""
    for step in steps(job):
        if step.get("n") == n:
            if not any(o["path"] == rel and o.get("copy")
                       for o in step.get("outputs") or []):
                return None
            path = (_steps_dir(job) / f"{n:04d}" / rel).resolve()
            root = (_steps_dir(job) / f"{n:04d}").resolve()
            if path.is_relative_to(root) and path.is_file():
                return path
            return None
    return None


# ------------------------------------------------------------- versions

def _versions(job) -> List[dict]:
    """Each source version: its number, when it began and ended, and the
    approvals given during it (job.json `rounds`, drop_apply)."""
    control = job.control
    current = control.get("drop_round") or {"n": 1}
    out = []
    began = control.get("created_at")
    for rnd in control.get("rounds") or []:
        out.append({"n": rnd.get("n", 1),
                    "began": rnd.get("applied_at") or began,
                    "ended": rnd.get("ended_at"),
                    "s4_attempt": rnd.get("s4_attempt"),
                    "s5_from": rnd.get("s5_from"),
                    "approvals": dict(rnd.get("approvals") or {})})
        began = rnd.get("ended_at")
    approvals = dict(control.get("approvals") or {})
    out.append({"n": current.get("n", 1),
                "began": current.get("applied_at") or began, "ended": None,
                "s4_attempt": current.get("s4_attempt"),
                "s5_from": current.get("s5_from"),
                "approvals": approvals})
    g0 = approvals.get("G0")
    if g0:                       # G0 stands across versions: it is the first's
        out[0]["approvals"]["G0"] = g0
        if len(out) > 1:
            out[-1]["approvals"].pop("G0", None)
    return out


def _version_at(versions: List[dict], ts: Optional[float]) -> int:
    if ts is None:
        return versions[-1]["n"]
    for v in reversed(versions):
        began = _ts(v["began"])
        if began is None or ts >= began:
            return v["n"]
    return versions[0]["n"]


def _attempt_version(versions: List[dict], rel: str) -> Optional[int]:
    """The version an s4/s5 attempt belongs to: each version opens its own
    (drop_apply's `s4_attempt`, `s5_from`). Exact, where times are not."""
    parts = rel.split("/")
    if len(parts) < 3 or parts[0] not in ("s4", "s5") \
            or not parts[1].startswith("attempt-"):
        return None
    try:
        attempt = int(parts[1].split("-")[1])
    except ValueError:
        return None
    key = "s4_attempt" if parts[0] == "s4" else "s5_from"
    n = versions[0]["n"]
    for v in versions:
        first = v.get(key)
        if first is not None and attempt >= first:
            n = v["n"]
    return n


def _inferred(job, versions: List[dict],
              before: Optional[float]) -> List[dict]:
    """Steps rebuilt from files written before the log began."""
    job_dir = job.store.job_dir
    groups: Dict[Tuple[int, str], dict] = {}
    for rel, (size, mtime_ns) in scan(job_dir).items():
        phase = phase_of(rel)
        ts = mtime_ns / 1e9
        if phase is None or (before is not None and ts >= before):
            continue
        n = _attempt_version(versions, rel) or _version_at(versions, ts)
        if rel.startswith("drops/"):          # archived when d(n) applied
            n = min(n, int(rel.split("/")[1][1:]) - 1)
        group = groups.setdefault((n, phase), {
            "n": None, "version": n, "kind": "inferred", "phase": phase,
            "action": "from its files (timings were not recorded yet)",
            "target": None, "started_at": None, "finished_at": None,
            "seconds": None, "status": "done", "outputs": []})
        group["outputs"].append({"path": rel, "bytes": size,
                                 "change": "new", "copy": False})
        if group["finished_at"] is None or ts > _ts(group["finished_at"]):
            group["finished_at"] = _iso(ts)
    for g in groups.values():
        g["outputs"].sort(key=lambda o: o["path"])
    return list(groups.values())


def _write_backs(job) -> List[dict]:
    """Post-editing and glossary write-backs: a person's step."""
    out = []
    for path in sorted((job.store.job_dir / "post-edits").glob("*.json")):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        at = _ts(rec.get("at"))
        if rec.get("kind") == "glossary":
            count = sum(int(rec.get(k) or 0)
                        for k in ("added", "changed", "removed"))
            action = (f"glossary edits written back: {count} "
                      f"term{'' if count == 1 else 's'}")
        else:
            count = int(rec.get("applied") or 0)
            action = (f"post-editing written back: {count} "
                      f"string{'' if count == 1 else 's'}")
        out.append({
            "n": None, "kind": "write-back", "phase": "FLAGGED",
            "action": action,
            "target": rec.get("locale"), "by": rec.get("by"),
            "started_at": None,
            "finished_at": _iso(at) if at is not None else None,
            "seconds": None, "status": "done",
            "outputs": [{"path": path.relative_to(
                job.store.job_dir).as_posix(), "bytes": path.stat().st_size,
                "change": "new", "copy": False}]})
    return out


def _drop_review(job, n: int) -> Tuple[Optional[dict], Optional[dict]]:
    """Version `n`'s upload and its confirmed comparison (INTAKE's place
    after the first version)."""
    from . import drops as dr
    manifest = dr._read(dr._dir(job, n) / "manifest.json", {}) or {}
    upload = None
    if manifest.get("at"):
        files = manifest.get("files") or []
        upload = {"n": None, "kind": "upload", "phase": "INTAKE",
                  "action": f"source version {n} uploaded ({len(files)} "
                            f"file{'' if len(files) == 1 else 's'})"
                            + (f": {manifest['note']}"
                               if manifest.get("note") else ""),
                  "target": None, "by": manifest.get("by"),
                  "started_at": None, "finished_at": manifest["at"],
                  "seconds": None, "status": "done", "outputs": []}
    gate = None
    try:
        rec = dr.review(job, n)
        if rec.decided_at and rec.state == "confirmed":
            gate = {"gate": "review", "name": "version comparison confirmed",
                    "by": rec.decided_by, "at": rec.decided_at, "note": None}
    except Exception:                                 # noqa: BLE001
        pass
    return upload, gate


# ------------------------------------------------------------- the view

def _public(step: dict) -> dict:
    keep = ("n", "kind", "action", "target", "by", "started_at",
            "finished_at", "seconds", "status", "error", "outputs",
            "removed", "databases", "ai_calls", "ai_tokens", "superseded",
            "rewindable")
    return {k: step.get(k) for k in keep if k in step}


def _cell(phase: str, all_runs: List[dict]) -> dict:
    # A superseded run is listed but no longer counts (#72 step 2).
    runs = [r for r in all_runs if not r.get("superseded")]
    times = [t for r in runs for t in (r.get("started_at"),
                                       r.get("finished_at")) if t]
    secs = [r["seconds"] for r in runs if r.get("seconds") is not None]
    return {"phase": phase,
            "started_at": min(times, key=_ts) if times else None,
            "finished_at": max((r["finished_at"] for r in runs
                                if r.get("finished_at")),
                               key=_ts, default=None),
            "seconds": round(sum(secs), 1) if secs else None,
            "errors": sum(1 for r in runs if r.get("status") == "error"),
            "runs": sorted(all_runs, key=lambda r: _ts(r.get("finished_at")
                                                   or r.get("started_at"))
                           or 0.0),
            "gate": None, "undone": [], "state": "upcoming"}


def _progress(job, work: Optional[frozenset]) -> Dict[str, dict]:
    out = {}
    for locale in job._intake().target_locales:
        if not job.store.run_db_path(locale).exists():
            continue
        rows = job._run_db(locale).all_segments()
        entry = {"translated": sum(1 for r in rows
                                   if r["status"] != "pending"),
                 "total": len(rows),
                 "post_edit": sum(1 for r in rows
                                  if r["status"] in ("mtpe", "flagged"))}
        if work is not None:
            mine = [r for r in rows if r["uid"] in work]
            entry["version_translated"] = sum(1 for r in mine
                                              if r["status"] != "pending")
            entry["version_total"] = len(mine)
            entry["version_post_edit"] = sum(
                1 for r in mine if r["status"] in ("mtpe", "flagged"))
        out[locale] = entry
    return out


def timeline(job) -> dict:
    """The job by source version and stage (see the module doc)."""
    from . import drop_apply
    stage = job.derive()
    versions = _versions(job)
    logged = steps(job)
    since = _ts(logged[0]["started_at"]) if logged else None
    current_n = versions[-1]["n"]
    rewinds = job.control.get("rewinds") or []
    superseded = {n: r["id"] for r in rewinds
                  for n in r.get("superseded") or []}
    for s in logged:
        if s.get("n") in superseded:
            s["superseded"] = superseded[s["n"]]
        else:
            s["rewindable"] = (
                s.get("version", 1) == current_n
                and not (s.get("phase") == "INGEST" and str(
                    s.get("action", "")).startswith("apply source version"))
                and (_steps_dir(job) / f"{s['n']:04d}" / "start.json"
                     ).exists())
    runs = ([s for s in logged if s.get("phase")]
            + _inferred(job, versions, since) + _write_backs(job))
    revocations = list(job.control.get("revocations") or [])
    for r in rewinds:
        for gate, a in (r.get("cleared_approvals") or {}).items():
            revocations.append({
                "gate": gate, "by": r.get("by"), "at": r.get("at"),
                "version": r.get("version"),
                "reason": ("went back to step " + str(r.get("to_step"))
                           if r.get("kind") == "step"
                           else f"version {r.get('version')} undone")
                + f": {r.get('reason')}"})
    # A version undone (and not applied again) keeps its lane, marked.
    # (Not in `versions`: those place runs and approvals by time.)
    known = {v["n"] for v in versions}
    undone = [{"n": n, "began": None, "ended": None, "approvals": {},
               "undone": True}
              for n in sorted({s.get("version") for s in logged
                               if s.get("version")
                               and s["version"] not in known})]
    order = list(PHASES)
    at = (order.index(stage.phase) if stage.phase in order
          else len(order))                    # INCREMENTAL: all done

    lanes = []
    for v in sorted(versions + undone, key=lambda v: v["n"]):
        n = v["n"]
        mine: Dict[str, List[dict]] = {p: [] for p in PHASES}
        for r in runs:
            rn = r.get("version") or _version_at(
                versions, _ts(r.get("finished_at") or r.get("started_at")))
            if rn == n and r["phase"] in mine:
                mine[r["phase"]].append(_public(r))
        gate_review = None
        if n > 1:
            upload, gate_review = _drop_review(job, n)
            if upload:
                mine["INTAKE"].insert(0, upload)
        cells = {p: _cell(p, mine[p]) for p in PHASES}
        for gate, a in v["approvals"].items():
            phase = GATE_PHASE.get(gate)
            if phase:
                cells[phase]["gate"] = {"gate": gate, "by": a.get("by"),
                                        "at": a.get("at"),
                                        "note": a.get("note")}
        if gate_review and cells["INTAKE"]["gate"] is None:
            cells["INTAKE"]["gate"] = gate_review
        for rec in revocations:
            phase = GATE_PHASE.get(rec.get("gate"))
            where = rec.get("version") or _version_at(
                versions, _ts(rec.get("at")))
            if phase and where == n:
                cells[phase]["undone"].append(
                    {k: rec.get(k) for k in ("gate", "by", "at", "reason")})
        for i, p in enumerate(PHASES):
            if v.get("undone"):         # its runs no longer count
                cells[p]["state"] = "upcoming"
            elif n != current_n or i < at:
                cells[p]["state"] = "done"
            elif i == at:
                cells[p]["state"] = "waiting" if stage.gate else "current"
        lanes.append({"n": n, "began": v["began"], "ended": v["ended"],
                      "current": n == current_n and not v.get("undone"),
                      "undone": bool(v.get("undone")),
                      "phases": [cells[p] for p in PHASES]})

    rnd = drop_apply.current(job)
    return {"recorded_since": logged[0]["started_at"] if logged else None,
            "phase": stage.phase, "gate": stage.gate,
            "version": current_n if rnd else None,
            "versions": lanes,
            "progress": _progress(job, drop_apply.work_uids(job))}
