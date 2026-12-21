"""Undo a gate approval, one gate at a time (#39, part of #72).

Approving a gate does more than record it: G1 freezes the glossaries, G3
marks every queued string accepted, wipes its findings and writes TM rows,
and every approval lets later stages run and write artifacts. So an undo
must put the job back as it was, not just delete the approval record.

## Snapshots

`Job.approve` calls `take_snapshot` before the gate's side effects run:

    jobs/<id>/snapshots/<gate>-<utc>/
        snapshot.json        gate, at, databases, stage files + sha256
        db/runs/<locale>.db  copies (sqlite backup API, consistent)
        db/assets/tm.db, db/assets/observations.db
        stages/s0..s7/...    the stage artifacts as they were

## Undo

Only the most recently approved gate can be undone; repeat to go further.

1. **Archive.** Stage files that are new or changed since the snapshot move
   to `jobs/<id>/revoked/<gate>-<utc>/files/`. Frozen glossaries, later
   attempts and test or release outputs are archived, never deleted.
2. **Restore.** Snapshot copies replace the stage files and databases.
   Databases created after the snapshot are archived too.
3. **Record.** The approval leaves `job.json`, and an audit record is
   appended to `revocations`.
4. **Re-apply.** Post-editing sessions written back after the snapshot are
   applied again, so no human edit is lost.
5. **Roll back on failure.** Before any change, the whole state is copied
   to `revoked/<gate>-<utc>/before-undo/`. If re-applying fails, the job is
   restored from that copy and the undo is refused, so nothing changes.

An approval made before snapshots existed can only be undone best-effort,
and only on request. That removes the approval and archives stage files
written after it, but leaves the databases alone. The result lists what
could not be reversed.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

SNAPSHOTS_DIR = "snapshots"
REVOKED_DIR = "revoked"
STAGE_DIRS = tuple(f"s{i}" for i in range(8))
GATE_ORDER = ("G0", "SA", "G1", "G2", "G3", "G4", "G5")

#: What a best-effort undo (no snapshot) cannot put back, per gate.
NOT_REVERSIBLE = {
    "G1": [],
    "G3": ["string statuses, findings and TM entries that approving G3 "
           "set (no snapshot was taken when it was approved)"],
}
NOT_REVERSIBLE_DEFAULT = ["changes later stages made to the translation "
                          "databases (no snapshot was taken when it was "
                          "approved)"]


class UndoRefused(ValueError):
    """The undo cannot be done; the message says why. Nothing changed."""


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse(at: str) -> float:
    return datetime.fromisoformat(at).timestamp()


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _db_paths(job_dir: Path) -> List[str]:
    """The job's mutable databases, relative to the job folder."""
    out = sorted(p.relative_to(job_dir).as_posix()
                 for p in (job_dir / "runs").glob("*.db"))
    for name in ("assets/tm.db", "assets/observations.db"):
        if (job_dir / name).exists():
            out.append(name)
    return out


def _stage_files(job_dir: Path) -> Dict[str, str]:
    out = {}
    for stage in STAGE_DIRS:
        root = job_dir / stage
        if root.is_dir():
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    out[path.relative_to(job_dir).as_posix()] = _sha(path)
    return out


def _copy_db(source: Path, dest: Path) -> None:
    """A consistent copy, even while another connection has it open."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(source)
    dst = sqlite3.connect(dest)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _copy_state(job_dir: Path, folder: Path) -> dict:
    """Copy every database and stage file of the job into `folder`."""
    dbs = _db_paths(job_dir)
    for rel in dbs:
        _copy_db(job_dir / rel, folder / "db" / rel)
    files = _stage_files(job_dir)
    for rel in files:
        dest = folder / "stages" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(job_dir / rel, dest)
    return {"dbs": dbs, "files": files}


def _unique(folder: Path) -> Path:
    candidate, n = folder, 2
    while candidate.exists():
        candidate = folder.with_name(f"{folder.name}-{n}")
        n += 1
    return candidate


# ------------------------------------------------------------- snapshots

def take_snapshot(job, gate: str) -> Path:
    """The job's mutable state just before `gate`'s approval takes effect."""
    job_dir = job.store.job_dir
    folder = _unique(job_dir / SNAPSHOTS_DIR / f"{gate}-{_stamp()}")
    folder.mkdir(parents=True)
    state = _copy_state(job_dir, folder)
    (folder / "snapshot.json").write_text(json.dumps(
        {"gate": gate, "at": _now(), **state}, ensure_ascii=False,
        indent=2), encoding="utf-8")
    return folder


def latest_snapshot(job, gate: str) -> Optional[Path]:
    """The newest snapshot taken for `gate` (a gate approved, undone and
    approved again has several; the last approval's is the newest)."""
    root = job.store.job_dir / SNAPSHOTS_DIR
    found = []
    for folder in root.glob(f"{gate}-*"):
        meta = folder / "snapshot.json"
        if meta.exists():
            found.append((json.loads(meta.read_text("utf-8"))["at"],
                          folder.name, folder))
    return max(found)[2] if found else None


def _meta(folder: Path) -> dict:
    return json.loads((folder / "snapshot.json").read_text("utf-8"))


def latest_approved_gate(control: dict) -> Optional[str]:
    approved = [g for g in GATE_ORDER if g in control.get("approvals", {})]
    return approved[-1] if approved else None


# ------------------------------------------------------------------ plan

@dataclass
class Plan:
    gate: str
    approved: dict
    snapshot: Optional[str]
    snapshot_at: Optional[str]
    best_effort: bool
    restore_dbs: List[str] = field(default_factory=list)
    archive_dbs: List[str] = field(default_factory=list)
    archive: List[str] = field(default_factory=list)
    restore_files: List[str] = field(default_factory=list)
    reapply: List[dict] = field(default_factory=list)
    not_reversed: List[str] = field(default_factory=list)

    def public(self) -> dict:
        out = asdict(self)
        out["reapply"] = [{k: s.get(k) for k in
                           ("id", "kind", "locale", "written_back_at")}
                          for s in self.reapply]
        return out


def plan_undo(job, gate: str, *, post_edits: Sequence[dict] = (),
              best_effort: bool = False) -> Plan:
    """What undoing `gate` would do. Raises UndoRefused when it can't."""
    control = job.control
    approval = control.get("approvals", {}).get(gate)
    if approval is None:
        raise UndoRefused(f"{gate} is not approved")
    latest = latest_approved_gate(control)
    if latest != gate:
        raise UndoRefused(f"only the most recent approval can be undone: "
                          f"undo {latest} first")
    rnd = control.get("drop_round")
    from .drop_apply import ROUND_GATES
    if rnd and gate not in ROUND_GATES:
        # A round clears every other gate, so only G0 can predate it.
        # Its snapshot predates the new version: restoring it would undo
        # the version too, which is a separate step (#125, PR 5).
        raise UndoRefused(
            f"{gate} was approved before source version {rnd['n']} was "
            f"applied, so undoing it would also undo that version")
    job_dir = job.store.job_dir
    current = _stage_files(job_dir)
    snapshot = latest_snapshot(job, gate)
    if snapshot is not None:
        meta = _meta(snapshot)
        before = meta["files"]
        live_dbs = _db_paths(job_dir)
        return Plan(
            gate=gate, approved=approval, snapshot=snapshot.name,
            snapshot_at=meta["at"], best_effort=False,
            restore_dbs=list(meta["dbs"]),
            archive_dbs=[d for d in live_dbs if d not in meta["dbs"]],
            archive=[r for r, sha in current.items() if before.get(r) != sha],
            restore_files=[r for r, sha in before.items()
                           if current.get(r) != sha],
            # Times are to the second, so ">=" also catches a session
            # written back in the snapshot's own second; re-applying one
            # already in the snapshot is a no-op (write-back is idempotent).
            reapply=[s for s in post_edits
                     if s.get("written_back_at")
                     and _parse(s["written_back_at"]) >= _parse(meta["at"])])
    if not best_effort:
        raise UndoRefused(
            f"{gate} was approved before approvals were snapshotted, so it "
            f"cannot be fully undone. A best-effort undo removes the "
            f"approval and archives files written after it, but leaves the "
            f"translation databases as they are")
    # The approval time is stored to the second, so a file written in the
    # same second may predate it: only files at least a second later are
    # archived. Keeping a later file is safer than archiving an earlier one.
    since = _parse(approval["at"])
    return Plan(
        gate=gate, approved=approval, snapshot=None, snapshot_at=None,
        best_effort=True,
        archive=[r for r in current
                 if (job_dir / r).stat().st_mtime >= since + 1],
        not_reversed=list(NOT_REVERSIBLE.get(gate, NOT_REVERSIBLE_DEFAULT)))


# ------------------------------------------------------------------ undo

def _move(job_dir: Path, rel: str, dest_root: Path) -> None:
    dest = dest_root / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(job_dir / rel), str(dest))


def _restore_state(job_dir: Path, folder: Path, meta: dict) -> None:
    """Make the job's stage files and databases match a state copy."""
    keep = set(meta["files"])
    for rel in list(_stage_files(job_dir)):
        if rel not in keep:
            (job_dir / rel).unlink()
    for rel in keep:
        dest = job_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(folder / "stages" / rel, dest)
    for rel in _db_paths(job_dir):
        if rel not in meta["dbs"]:
            (job_dir / rel).unlink()
    for rel in meta["dbs"]:
        _copy_db(folder / "db" / rel, job_dir / rel)


def undo(job, gate: str, *, by: str, reason: str,
         post_edits: Sequence[dict] = (),
         reapply: Optional[Callable[[dict], dict]] = None,
         best_effort: bool = False) -> dict:
    """Undo `gate`'s approval. `post_edits`: the job's written-back PE
    sessions ({id, kind, locale, written_back_at, edits}); `reapply(s)`
    applies one again (default: the Job's own write-back methods)."""
    if not (reason or "").strip():
        raise UndoRefused("say why the approval is being undone")
    plan = plan_undo(job, gate, post_edits=post_edits,
                     best_effort=best_effort)
    from . import glossary_log
    glossary_before = glossary_log.version_map(job)
    job_dir = job.store.job_dir
    revoked = _unique(job_dir / REVOKED_DIR / f"{gate}-{_stamp()}")
    files_dir = revoked / "files"
    control_before = job.control

    if plan.best_effort:
        for rel in plan.archive:
            _move(job_dir, rel, files_dir)
        reapplied: List[dict] = []
    else:
        # Everything as it is now, so a failed re-apply can be rolled back
        # and the undo refused with nothing changed.
        before = revoked / "before-undo"
        before_meta = _copy_state(job_dir, before)
        snapshot = job_dir / SNAPSHOTS_DIR / plan.snapshot
        try:
            for rel in plan.archive:
                _move(job_dir, rel, files_dir)
            for rel in plan.archive_dbs:
                _move(job_dir, rel, files_dir)
            for rel in plan.restore_files:
                dest = job_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(snapshot / "stages" / rel, dest)
            for rel in plan.restore_dbs:
                _copy_db(snapshot / "db" / rel, job_dir / rel)
            control = job.control
            control["approvals"].pop(gate, None)
            job.store.save_control(control)
            apply = reapply or job.reapply_post_edits
            reapplied = []
            for session in plan.reapply:
                result = apply(session)
                reapplied.append({
                    "id": session["id"], "kind": session["kind"],
                    "locale": session["locale"],
                    **{k: result.get(k) for k in
                       ("applied", "changed", "added", "removed")
                       if k in result},
                    "skipped": len(result.get("skipped") or [])})
        except Exception as err:
            _restore_state(job_dir, before, before_meta)
            job.store.save_control(control_before)
            shutil.rmtree(revoked, ignore_errors=True)
            raise UndoRefused(
                f"a post-editing session could not be applied again after "
                f"the undo ({err}); nothing was changed") from err

    record = {"gate": gate, "by": by, "at": _now(), "reason": reason.strip(),
              "approved": plan.approved, "snapshot": plan.snapshot,
              "best_effort": plan.best_effort,
              "archived_to": revoked.relative_to(job_dir).as_posix(),
              "archived": plan.archive + plan.archive_dbs,
              "restored": plan.restore_files + plan.restore_dbs,
              "reapplied_pe": reapplied,
              "not_reversed": plan.not_reversed}
    control = job.control
    control["approvals"].pop(gate, None)
    control.setdefault("revocations", []).append(record)
    job.store.save_control(control)
    revoked.mkdir(parents=True, exist_ok=True)
    (revoked / "revocation.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    glossary_log.note_removed(job, glossary_before, by=by,
                              how=f"undo {gate} approval", reason=reason)
    return record
