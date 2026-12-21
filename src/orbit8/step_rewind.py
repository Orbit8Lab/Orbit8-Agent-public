"""Go back to a step, or undo a source version (#72 step 2, #125 PR 5).

`rewind.py` undoes one gate approval from the snapshot taken before it.
This module goes back further and finer: to the start of any step of the
current source version, or to before the version itself.

## Checkpoints

At the start of every step (timeline.recording), the job's pipeline state
is recorded in `steps/NNNN/start.json`:

- **files:** every stage file (`s0`…`s7`) and `post_edit_lqa.json`, by
  sha256. Each content is stored once, in `steps/blobs/`, however many
  steps it outlives.
- **dbs:** the run databases, TM and observations. A database is copied
  (`steps/NNNN/db/`) only when it changed since the last checkpoint;
  otherwise the checkpoint points at the step that holds its copy.
- **dirs:** the s4/s5 attempt folders. Translation and LQA write into the
  newest one, so an empty folder matters as much as a file.
- **control:** the approvals and the version round (`drop_round`).

## Rewind to a step

Returns the job to the start of step N:

1. **Before anything,** the whole state is copied to `rewound/<id>/before/`,
   so a failure puts everything back and the rewind is refused.
2. **Archive.** Files and databases that are new or changed since step N
   started move to `rewound/<id>/files/`. Nothing is deleted.
3. **Restore** the checkpoint's files, databases and attempt folders, and
   its approvals: an approval given after step N started is cleared.
4. **Re-apply** post-editing sessions written back since step N started,
   so no person's edits are lost. A string whose text has changed since
   the session began is skipped, as any write-back does.
5. **Record.** Steps N and later are *superseded* (kept in the log, shown
   struck through on the status bar), and an audit record is appended to
   `job.json` `rewinds`. The job does not run by itself: the person
   resumes it.

Only steps of the current version, logged with a checkpoint, can be
rewound to; the version's own first step (applying it) is undone with
"undo this version" instead.

## Undo a version

Returns the job to just before source version N applied, from the
snapshot taken then (`snapshots/drop-dNN-*`, which every applied version
has): files, databases, attempt folders and the version's control fields
(approvals, round, retired strings, source files). The version's archived
outputs (`drops/dNN/previous/`) and its applied record are archived; its
review opens again, so it can be corrected, confirmed again or discarded.
Only the newest applied version can be undone, and not while a later one
is waiting.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .rewind import (SNAPSHOTS_DIR, STAGE_DIRS, UndoRefused, _copy_db,
                     _copy_state, _db_paths, _parse, _restore_state, _stamp,
                     _unique)

STEPS_DIR = "steps"
BLOBS = "blobs"
START = "start.json"
REWOUND_DIR = "rewound"
#: Job-root files that are pipeline state too.
ROOT_STATE = ("post_edit_lqa.json",)
#: What a checkpoint keeps of job.json; the rest (settings, audit) stays.
CONTROL_KEYS = ("approvals", "drop_round")
#: What undoing a version restores of job.json (drop_apply sets them).
VERSION_KEYS = ("approvals", "drop_round", "rounds", "retired_strings",
                "source_files")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _steps(job) -> Path:
    return job.store.job_dir / STEPS_DIR


def _blob(job, sha: str) -> Path:
    return _steps(job) / BLOBS / sha[:2] / sha


# --------------------------------------------------------- checkpoints

def _state_files(job_dir: Path) -> Dict[str, Tuple[int, int]]:
    out: Dict[str, Tuple[int, int]] = {}
    for stage in STAGE_DIRS:
        root = job_dir / stage
        if root.is_dir():
            for path in root.rglob("*"):
                if path.is_file():
                    st = path.stat()
                    out[path.relative_to(job_dir).as_posix()] = (
                        st.st_size, st.st_mtime_ns)
    for name in ROOT_STATE:
        path = job_dir / name
        if path.is_file():
            st = path.stat()
            out[name] = (st.st_size, st.st_mtime_ns)
    return out


def _attempt_dirs(job_dir: Path) -> List[str]:
    return sorted(p.relative_to(job_dir).as_posix()
                  for stage in ("s4", "s5")
                  for p in (job_dir / stage).glob("attempt-*") if p.is_dir())


def _db_stamp(job_dir: Path, rel: str) -> int:
    stamps = []
    for path in (job_dir / rel, job_dir / f"{rel}-wal"):
        try:
            stamps.append(path.stat().st_mtime_ns)
        except OSError:
            pass
    return max(stamps, default=0)


def _last_start(job) -> Optional[dict]:
    root = _steps(job)
    if not root.is_dir():
        return None
    for folder in sorted((p for p in root.iterdir() if p.name.isdigit()),
                         key=lambda p: int(p.name), reverse=True):
        path = folder / START
        if path.exists():
            try:
                return json.loads(path.read_text("utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
    return None


def checkpoint(job, folder: Path) -> dict:
    """Record the job's pipeline state in `folder/start.json` (see the
    module doc). Unchanged files are not hashed again; unchanged
    databases are not copied again."""
    job_dir = job.store.job_dir
    prev = _last_start(job) or {}
    known = prev.get("files") or {}
    files = {}
    for rel, (size, mtime) in sorted(_state_files(job_dir).items()):
        old = known.get(rel)
        if old and old.get("size") == size and old.get("mtime") == mtime:
            sha = old["sha"]
        else:
            sha = _sha(job_dir / rel)
        blob = _blob(job, sha)
        if not blob.exists():
            blob.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(job_dir / rel, blob)
        files[rel] = {"sha": sha, "size": size, "mtime": mtime}
    old_dbs = prev.get("dbs") or {}
    dbs = {}
    for rel in _db_paths(job_dir):
        stamp = _db_stamp(job_dir, rel)
        old = old_dbs.get(rel)
        if old and old.get("stamp") == stamp and (
                _steps(job) / old["copy"] / "db" / rel).exists():
            dbs[rel] = old
            continue
        _copy_db(job_dir / rel, folder / "db" / rel)
        dbs[rel] = {"stamp": stamp, "copy": folder.name}
    control = job.control
    record = {"at": _now(), "files": files, "dbs": dbs,
              "dirs": _attempt_dirs(job_dir),
              "control": {k: control.get(k) for k in CONTROL_KEYS}}
    (folder / START).write_text(json.dumps(record, ensure_ascii=False),
                                encoding="utf-8")
    return record


# ---------------------------------------------------------------- plan

@dataclass
class Plan:
    kind: str                         # "step" | "version"
    target: int                       # step number or version number
    at: Optional[str]                 # the state returned to, as of
    superseded: List[int] = field(default_factory=list)
    redo: List[dict] = field(default_factory=list)
    cleared: Dict[str, dict] = field(default_factory=dict)
    archive: List[str] = field(default_factory=list)
    restore_files: List[str] = field(default_factory=list)
    restore_dbs: List[str] = field(default_factory=list)
    archive_dbs: List[str] = field(default_factory=list)
    reapply: List[dict] = field(default_factory=list)
    estimate: Dict[str, object] = field(default_factory=dict)

    def public(self) -> dict:
        out = asdict(self)
        out["reapply"] = [{k: s.get(k) for k in
                           ("id", "kind", "locale", "written_back_at")}
                          for s in self.reapply]
        return out


def _current_version(job) -> int:
    return int((job.control.get("drop_round") or {}).get("n") or 1)


def _active_steps(job) -> List[dict]:
    """The step log without steps an earlier rewind superseded."""
    from .timeline import steps
    gone = {n for r in job.control.get("rewinds") or []
            for n in r.get("superseded") or []}
    return [s for s in steps(job) if s.get("n") not in gone]


def _is_apply(step: dict) -> bool:
    return step.get("phase") == "INGEST" and str(
        step.get("action", "")).startswith("apply source version")


def _estimate(steps: List[dict]) -> Dict[str, object]:
    """What redoing `steps` cost last time, from their logged AI use."""
    counted = [s for s in steps if s.get("ai_calls") is not None]
    return {"ai_calls": sum(int(s["ai_calls"]) for s in counted),
            "ai_tokens": int(sum(float(s.get("ai_tokens") or 0)
                                 for s in counted)),
            "steps_with_ai": sum(1 for s in counted if s["ai_calls"]),
            "unknown_steps": len(steps) - len(counted)}


def _redo(steps: List[dict]) -> List[dict]:
    return [{k: s.get(k) for k in ("n", "kind", "phase", "action", "target",
                                   "seconds", "ai_calls")} for s in steps]


def _current_shas(job, files: Dict[str, Tuple[int, int]]) -> Dict[str, str]:
    known = (_last_start(job) or {}).get("files") or {}
    out = {}
    for rel, (size, mtime) in files.items():
        old = known.get(rel)
        out[rel] = (old["sha"] if old and old.get("size") == size
                    and old.get("mtime") == mtime
                    else _sha(job.store.job_dir / rel))
    return out


def _reapply(post_edits: Sequence[dict], since: str) -> List[dict]:
    # Times are to the second, so ">=" also catches a session written back
    # in the checkpoint's own second; write-back is idempotent.
    return [s for s in post_edits if s.get("written_back_at")
            and _parse(s["written_back_at"]) >= _parse(since)]


def plan_rewind(job, n: int, *, post_edits: Sequence[dict] = ()) -> Plan:
    """What going back to the start of step `n` would do."""
    steps = _active_steps(job)
    step = next((s for s in steps if s.get("n") == n), None)
    if step is None:
        raise UndoRefused(f"there is no step {n} to go back to (or an "
                          f"earlier rewind already superseded it)")
    start_path = _steps(job) / f"{n:04d}" / START
    if not start_path.exists():
        raise UndoRefused(
            f"step {n} ran before steps were checkpointed, so the job "
            f"cannot go back to it; undo an approval instead")
    version = _current_version(job)
    if step.get("version", 1) != version:
        raise UndoRefused(
            f"step {n} belongs to source version {step.get('version', 1)}; "
            f"the job is on version {version}. Undo version {version} first")
    if _is_apply(step):
        raise UndoRefused(
            f"step {n} applied source version {version}; to go back before "
            f"it, undo the version")
    start = json.loads(start_path.read_text("utf-8"))
    job_dir = job.store.job_dir
    current = _current_shas(job, _state_files(job_dir))
    target = {rel: f["sha"] for rel, f in start["files"].items()}
    later = [s for s in steps if s["n"] >= n]
    approvals = job.control.get("approvals") or {}
    kept = (start["control"].get("approvals") or {})
    return Plan(
        kind="step", target=n, at=step.get("started_at") or start["at"],
        superseded=[s["n"] for s in later], redo=_redo(later),
        cleared={g: a for g, a in approvals.items() if g not in kept},
        archive=sorted(r for r, sha in current.items()
                       if target.get(r) != sha),
        restore_files=sorted(r for r, sha in target.items()
                             if current.get(r) != sha),
        restore_dbs=sorted(start["dbs"]),
        archive_dbs=[d for d in _db_paths(job_dir) if d not in start["dbs"]],
        reapply=_reapply(post_edits, start["at"]),
        estimate=_estimate(later))


def _version_snapshot(job, n: int) -> Optional[Path]:
    found = []
    for folder in (job.store.job_dir / SNAPSHOTS_DIR).glob(f"drop-d{n:02d}-*"):
        meta = folder / "snapshot.json"
        if meta.exists():
            found.append((folder.name, folder))
    return max(found)[1] if found else None


def plan_undo_version(job, n: int, *,
                      post_edits: Sequence[dict] = ()) -> Plan:
    """What undoing source version `n` would do."""
    from . import drops as dr
    from .review import DISCARDED
    rnd = job.control.get("drop_round")
    if not rnd or int(rnd.get("n") or 1) != n:
        raise UndoRefused(
            "only the version the job is on can be undone"
            + (f" (version {rnd['n']})" if rnd else "; it is on the first"))
    for later in dr.numbers(job):
        if later <= n or not (dr._dir(job, later) / "review.json").exists():
            continue
        if dr.review(job, later).state != DISCARDED:
            raise UndoRefused(
                f"source version {later} was uploaded after version {n}; "
                f"discard it first, since it was compared with version {n}")
    snapshot = _version_snapshot(job, n)
    if snapshot is None:
        raise UndoRefused(f"version {n} has no snapshot to return to")
    meta = json.loads((snapshot / "snapshot.json").read_text("utf-8"))
    job_dir = job.store.job_dir
    from .rewind import _stage_files
    current = _stage_files(job_dir)
    before = meta["files"]
    mine = [s for s in _active_steps(job) if s.get("version") == n]
    kept = (meta.get("control") or {}).get("approvals") or {}
    approvals = job.control.get("approvals") or {}
    previous = dr._dir(job, n) / "previous"
    extra = sorted(p.relative_to(job_dir).as_posix()
                   for p in previous.rglob("*") if p.is_file())
    if (dr._dir(job, n) / "applied.json").exists():
        extra.append(f"drops/d{n:02d}/applied.json")
    return Plan(
        kind="version", target=n, at=meta["at"],
        superseded=[s["n"] for s in mine], redo=_redo(mine),
        cleared={g: a for g, a in approvals.items()
                 if kept.get(g) != a},
        archive=sorted([r for r, sha in current.items()
                        if before.get(r) != sha] + extra),
        restore_files=sorted(r for r, sha in before.items()
                             if current.get(r) != sha),
        restore_dbs=list(meta["dbs"]),
        archive_dbs=[d for d in _db_paths(job_dir) if d not in meta["dbs"]],
        reapply=_reapply(post_edits, meta["at"]),
        estimate=_estimate(mine))


# ------------------------------------------------------------ carrying out

def _move(job_dir: Path, rel: str, dest_root: Path) -> None:
    src = job_dir / rel
    if not src.exists():
        return
    dest = dest_root / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))


def _prune_attempts(job_dir: Path, keep: Optional[List[str]]) -> None:
    """Attempt folders as the restored state had them: empty ones it did
    not have are removed (`keep=None`: any empty one past the newest
    holding a file), and the ones it had are there."""
    for stage in ("s4", "s5"):
        dirs = sorted((p for p in (job_dir / stage).glob("attempt-*")
                       if p.is_dir()), key=lambda p: p.name)
        holding = [p.name for p in dirs if any(p.rglob("*"))]
        for p in dirs:
            rel = p.relative_to(job_dir).as_posix()
            unwanted = (rel not in keep) if keep is not None else (
                not holding or p.name > max(holding))
            if unwanted and not any(f.is_file() for f in p.rglob("*")):
                shutil.rmtree(p)
    for rel in keep or []:
        (job_dir / rel).mkdir(parents=True, exist_ok=True)


def _save_root_state(job_dir: Path, folder: Path) -> List[str]:
    saved = []
    for name in ROOT_STATE:
        if (job_dir / name).is_file():
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copy2(job_dir / name, folder / name)
            saved.append(name)
    return saved


def _put_back(job, archive: Path, before: Path, meta: dict,
              roots: List[str], control: dict, dirs: List[str]) -> None:
    """Undo a half-done rewind: what was archived goes back (files outside
    the stage folders first, e.g. a version's drops/dNN/previous), then
    the stage files and databases as they were."""
    job_dir = job.store.job_dir
    if archive.is_dir():
        for path in sorted(archive.rglob("*")):
            if path.is_file():
                dest = job_dir / path.relative_to(archive)
                if not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(path), str(dest))
    _restore_state(job_dir, before, meta)
    for name in ROOT_STATE:
        if name in roots:
            shutil.copy2(before / "root" / name, job_dir / name)
        elif (job_dir / name).exists():
            (job_dir / name).unlink()
    _prune_attempts(job_dir, dirs)
    job.store.save_control(control)


def _carry_out(job, plan: Plan, *, by: str, reason: str,
               restore: Callable[[Path], None],
               set_control: Callable[[dict], None],
               reapply: Optional[Callable[[dict], dict]],
               after: Optional[Callable[[], None]] = None) -> dict:
    if not (reason or "").strip():
        raise UndoRefused("say why the job is going back")
    job_dir = job.store.job_dir
    from . import glossary_log
    glossary_before = glossary_log.version_map(job)
    rewinds = job.control.get("rewinds") or []
    rid = f"r{len(rewinds) + 1}"
    folder = _unique(job_dir / REWOUND_DIR / f"{rid}-{_stamp()}")
    archive = folder / "files"
    control_before = job.control
    before = folder / "before"
    before_meta = _copy_state(job_dir, before)
    roots = _save_root_state(job_dir, before / "root")
    dirs_before = _attempt_dirs(job_dir)
    try:
        for rel in plan.archive + plan.archive_dbs:
            _move(job_dir, rel, archive)
        restore(archive)
        control = job.control
        set_control(control)
        job.store.save_control(control)
        apply = reapply or job.reapply_post_edits
        reapplied = []
        for session in plan.reapply:
            result = apply(session)
            reapplied.append({
                "id": session["id"], "kind": session["kind"],
                "locale": session["locale"],
                **{k: result.get(k) for k in
                   ("applied", "changed", "added", "removed") if k in result},
                "skipped": len(result.get("skipped") or [])})
        if after:                   # last: nothing after it can fail
            after()
    except Exception as err:
        _put_back(job, archive, before, before_meta, roots, control_before,
                  dirs_before)
        shutil.rmtree(folder, ignore_errors=True)
        raise UndoRefused(f"going back failed ({type(err).__name__}: {err}); "
                          f"nothing was changed") from err
    record = {"id": rid, "kind": plan.kind,
              ("to_step" if plan.kind == "step" else "version"): plan.target,
              "by": by, "at": _now(), "reason": reason.strip(),
              "state_as_of": plan.at, "superseded": plan.superseded,
              "cleared_approvals": plan.cleared,
              "archived_to": folder.relative_to(job_dir).as_posix(),
              "archived": plan.archive + plan.archive_dbs,
              "restored": plan.restore_files + plan.restore_dbs,
              "reapplied_pe": reapplied, "estimate": plan.estimate}
    control = job.control
    control.setdefault("rewinds", []).append(record)
    job.store.save_control(control)
    (folder / "rewind.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    glossary_log.note_removed(job, glossary_before, by=by,
                              how=f"go back to {plan.kind} {plan.target}",
                              reason=reason)
    return record


def rewind(job, n: int, *, by: str, reason: str,
           post_edits: Sequence[dict] = (),
           reapply: Optional[Callable[[dict], dict]] = None) -> dict:
    """Go back to the start of step `n` (see the module doc)."""
    plan = plan_rewind(job, n, post_edits=post_edits)
    start = json.loads((_steps(job) / f"{n:04d}" / START).read_text("utf-8"))
    job_dir = job.store.job_dir

    def restore(_archive: Path) -> None:
        for rel in plan.restore_files:
            dest = job_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(_blob(job, start["files"][rel]["sha"]), dest)
        for rel, ref in start["dbs"].items():
            _copy_db(_steps(job) / ref["copy"] / "db" / rel, job_dir / rel)
        _prune_attempts(job_dir, start.get("dirs") or [])

    def set_control(control: dict) -> None:
        for key in CONTROL_KEYS:
            value = start["control"].get(key)
            if value is None:
                control.pop(key, None)
            else:
                control[key] = value

    return _carry_out(job, plan, by=by, reason=reason, restore=restore,
                      set_control=set_control, reapply=reapply)


def undo_version(job, n: int, *, by: str, reason: str,
                 post_edits: Sequence[dict] = (),
                 reapply: Optional[Callable[[dict], dict]] = None) -> dict:
    """Undo source version `n` (see the module doc)."""
    from . import drops as dr
    from .review import Correction, PENDING
    plan = plan_undo_version(job, n, post_edits=post_edits)
    snapshot = _version_snapshot(job, n)
    meta = json.loads((snapshot / "snapshot.json").read_text("utf-8"))
    job_dir = job.store.job_dir

    def restore(_archive: Path) -> None:
        for rel in plan.restore_files:
            dest = job_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(snapshot / "stages" / rel, dest)
        for rel in plan.restore_dbs:
            _copy_db(snapshot / "db" / rel, job_dir / rel)
        _prune_attempts(job_dir, None)
        shutil.rmtree(dr._dir(job, n) / "previous", ignore_errors=True)

    def set_control(control: dict) -> None:
        old = meta.get("control") or {}
        for key in VERSION_KEYS:
            if key in old:
                control[key] = old[key]
            else:
                control.pop(key, None)

    def reopen() -> None:
        rec = dr.review(job, n)
        rec.state, rec.decided_by, rec.decided_at = PENDING, None, None
        rec.corrections.append(Correction(
            by=by, note=f"version {n} was undone: {reason.strip()}"))
        dr._save_review(job, n, rec)

    return _carry_out(job, plan, by=by, reason=reason, restore=restore,
                      set_control=set_control, reapply=reapply, after=reopen)
