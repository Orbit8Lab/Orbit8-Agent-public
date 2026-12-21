"""The trash for deleted jobs and deleted post-editing sessions.

Deleting a job compresses it into `<jobs>/_trash/<id>-<utc>.tar.gz`:
its whole folder plus its post-editing work (`pe.json`, every row of the
job's sessions). A manifest beside it (`<id>-<utc>.json`) says what it
was and who deleted it, so the trash lists without opening archives.
A lead can restore an entry (the job comes back as it was, sessions and
all) or delete it for good.

A single post-editing session can be deleted too
(`<jobs>/_trash/pe-<session id>-<utc>.json` + `.pe.json.gz`, every row of
that session). Restoring it puts it back beside the job's other sessions;
what it already wrote into its job stays there either way.

Jobs deleted before the trash existed were moved, uncompressed, to
`<jobs>/_deleted/<id>-<utc>/` and their sessions erased; they are listed
too, and restore or purge the same way.

The store is passed in (duck-typed: `take_job`, `import_job`,
`take_session`, `import_sessions`) so this module does not import the
server.
"""
from __future__ import annotations

import gzip
import json
import re
import shutil
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

TRASH_DIR = "_trash"
#: Where deletes went before the trash (moved folders, no sessions).
LEGACY_DIR = "_deleted"
#: A deleted session's entry: `pe-<session id>-<utc stamp>`, its rows in
#: `<entry>.pe.json.gz` beside the manifest.
SESSION_PREFIX = "pe-"
SESSION_DATA = ".pe.json.gz"
#: `<job id>-<utc stamp>`: one path component, never hidden, never `..`,
#: so an id from a URL cannot name a path outside the trash.
_ENTRY = re.compile(r"^[^./\\][^/\\]*-\d{8}T\d{6}Z$")


class TrashError(Exception):
    """Base for refusals the API maps to HTTP statuses."""


class NotInTrash(TrashError):
    pass


class CannotRestore(TrashError):
    """The entry exists but cannot go back now (HTTP 409)."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _entry_id(entry_id: str) -> str:
    if not _ENTRY.match(entry_id or "") or ".." in entry_id:
        raise NotInTrash(f"no such trash entry: {entry_id}")
    return entry_id


def trash_job(root: Path, job_id: str, *, store, by: Optional[str],
              about: Dict[str, object]) -> dict:
    """Compress a job into the trash and take it out of service.

    The folder is renamed into the trash first, so the job leaves every
    list and route at once and no worker can write into it while it is
    packed. Its sessions come out of the database in the same step
    (`store.take_job`). If packing fails, both are put back and the
    error raised: a delete never loses the job. `about` is what the
    trash shows for it (game, tenant)."""
    root = Path(root)
    trash = root / TRASH_DIR
    stamp = _now().strftime("%Y%m%dT%H%M%SZ")
    entry = f"{job_id}-{stamp}"
    work = trash / f".{entry}.work"
    work.mkdir(parents=True)
    original = _size(root / job_id)
    shutil.move(str(root / job_id), str(work / "job"))
    pe = store.take_job(job_id)
    archive = trash / f"{entry}.tar.gz"
    partial = trash / f".{entry}.tar.gz.partial"
    try:
        (work / "pe.json").write_text(json.dumps(pe, ensure_ascii=False),
                                      encoding="utf-8")
        with tarfile.open(partial, "w:gz") as tar:
            tar.add(work / "job", arcname="job")
            tar.add(work / "pe.json", arcname="pe.json")
        with tarfile.open(partial, "r:gz") as tar:    # readable, complete
            if "job/job.json" not in tar.getnames():
                raise TrashError("the archive came out incomplete")
        partial.rename(archive)
    except BaseException:
        partial.unlink(missing_ok=True)
        shutil.move(str(work / "job"), str(root / job_id))
        store.import_job(pe)
        shutil.rmtree(work, ignore_errors=True)
        raise
    manifest = {
        "id": entry, "job_id": job_id, "kind": "archive",
        **about,
        "deleted_by": by, "deleted_at": _now().isoformat(timespec="seconds"),
        "size_bytes": archive.stat().st_size, "original_bytes": original,
        "pe_sessions": len(pe["tables"]["sessions"]),
    }
    (trash / f"{entry}.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    shutil.rmtree(work, ignore_errors=True)
    return manifest


def trash_session(root: Path, session_id: str, *, store, by: Optional[str],
                  about: Dict[str, object]) -> dict:
    """Take one post-editing session out of service into the trash.

    Its rows leave the database in one transaction (`store.take_session`)
    and are written, compressed, beside a manifest. If writing fails they
    are put back and the error raised: a delete never loses the work.
    `about` is what the trash shows (title, language, kind, tenant…)."""
    root = Path(root)
    trash = root / TRASH_DIR
    trash.mkdir(parents=True, exist_ok=True)
    stamp = _now().strftime("%Y%m%dT%H%M%SZ")
    entry = f"{SESSION_PREFIX}{session_id}-{stamp}"
    data = store.take_session(session_id)
    target = trash / f"{entry}{SESSION_DATA}"
    partial = trash / f".{entry}{SESSION_DATA}.partial"
    try:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        with gzip.open(partial, "wb") as fh:
            fh.write(raw)
        partial.rename(target)
        manifest = {
            "id": entry, "job_id": data["job_id"], "kind": "session",
            "session_id": session_id, **about,
            "deleted_by": by,
            "deleted_at": _now().isoformat(timespec="seconds"),
            "size_bytes": target.stat().st_size, "original_bytes": len(raw),
            "pe_sessions": 1,
        }
        (trash / f"{entry}.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=1),
            encoding="utf-8")
    except BaseException:
        partial.unlink(missing_ok=True)
        target.unlink(missing_ok=True)
        store.import_sessions(data)
        raise
    return manifest


def _held(trash: Path, manifest: dict) -> bool:
    """The entry's data is still there (manifests are written last)."""
    if manifest.get("kind") == "session":
        return (trash / f"{manifest['id']}{SESSION_DATA}").exists()
    return (trash / f"{manifest['id']}.tar.gz").exists()


def list_trash(root: Path, *, describe: Callable[[Path], dict],
               tenant_id: Optional[str] = None) -> List[dict]:
    """Every entry, newest first. `describe(folder)` reads game and
    tenant from a legacy folder's own files."""
    root = Path(root)
    out: List[dict] = []
    trash = root / TRASH_DIR
    if trash.is_dir():
        for path in trash.glob("*.json"):
            if not _ENTRY.match(path.stem):
                continue
            try:
                manifest = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if manifest.get("id") == path.stem and _held(trash, manifest):
                out.append(manifest)
    legacy = root / LEGACY_DIR
    if legacy.is_dir():
        for folder in legacy.iterdir():
            if folder.is_dir() and _ENTRY.match(folder.name):
                out.append(_legacy(folder, describe))
    if tenant_id:
        out = [e for e in out if e.get("tenant_id") == tenant_id]
    return sorted(out, key=lambda e: e.get("deleted_at") or "", reverse=True)


def _legacy(folder: Path, describe: Callable[[Path], dict]) -> dict:
    note: dict = {}
    try:
        note = json.loads((folder / "deleted.json").read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        pass
    job_id = note.get("job_id") or folder.name.rsplit("-", 1)[0]
    try:
        about = describe(folder)
    except Exception:                       # a damaged folder still lists
        about = {}
    size = _size(folder)
    return {"id": folder.name, "job_id": job_id, "kind": "folder",
            **about, "deleted_by": note.get("by"),
            "deleted_at": note.get("at"), "size_bytes": size,
            "original_bytes": size, "pe_sessions": None}


def get_entry(root: Path, entry_id: str, *,
              describe: Callable[[Path], dict]) -> dict:
    entry_id = _entry_id(entry_id)
    root = Path(root)
    manifest = root / TRASH_DIR / f"{entry_id}.json"
    if manifest.exists():
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if _held(root / TRASH_DIR, {**data, "id": entry_id}):
            return {**data, "id": entry_id}
    folder = root / LEGACY_DIR / entry_id
    if folder.is_dir():
        return _legacy(folder, describe)
    raise NotInTrash(f"no such trash entry: {entry_id}")


def restore(root: Path, entry_id: str, *, store,
            describe: Callable[[Path], dict]) -> str:
    """Put a job back where it was, with its post-editing sessions.
    Refused while another job holds its id. Returns the job id."""
    root = Path(root)
    entry = get_entry(root, entry_id, describe=describe)
    job_id = entry["job_id"]
    if entry["kind"] == "session":
        return _restore_session(root, entry, store=store)
    if (root / job_id).exists():
        raise CannotRestore(
            f"a job named {job_id} exists now; delete or rename it first")
    if entry["kind"] == "folder":
        folder = root / LEGACY_DIR / entry["id"]
        shutil.move(str(folder), str(root / job_id))
        (root / job_id / "deleted.json").unlink(missing_ok=True)
        return job_id

    trash = root / TRASH_DIR
    archive = trash / f"{entry['id']}.tar.gz"
    work = trash / f".{entry['id']}.restore"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    try:
        with tarfile.open(archive, "r:gz") as tar:
            # "data": no absolute paths, no `..`, no links out, no devices.
            tar.extractall(work, filter="data")
        if not (work / "job" / "job.json").exists():
            raise CannotRestore("the archive holds no job")
        pe = json.loads((work / "pe.json").read_text(encoding="utf-8"))
        pe["job_id"] = job_id
        shutil.move(str(work / "job"), str(root / job_id))
        try:
            store.import_job(pe)
        except BaseException:
            shutil.move(str(root / job_id), str(work / "job"))
            raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
    # Only once the job is back: until then the archive is the copy.
    archive.unlink()
    (trash / f"{entry['id']}.json").unlink(missing_ok=True)
    return job_id


def _restore_session(root: Path, entry: dict, *, store) -> str:
    """Put a deleted session back. Its job must be here (restore the job
    first if it was deleted too); a standalone file session has none."""
    if not entry.get("standalone") and \
            not (root / entry["job_id"] / "job.json").exists():
        raise CannotRestore(f"its job {entry['job_id']} is not here; "
                            f"restore the job first")
    trash = root / TRASH_DIR
    data_path = trash / f"{entry['id']}{SESSION_DATA}"
    with gzip.open(data_path, "rb") as fh:
        data = json.loads(fh.read().decode("utf-8"))
    store.import_sessions(data)
    data_path.unlink()
    (trash / f"{entry['id']}.json").unlink(missing_ok=True)
    return entry["job_id"]


def purge(root: Path, entry_id: str, *,
          describe: Callable[[Path], dict]) -> dict:
    """Delete an entry for good. Returns what it was."""
    root = Path(root)
    entry = get_entry(root, entry_id, describe=describe)
    if entry["kind"] == "folder":
        shutil.rmtree(root / LEGACY_DIR / entry["id"])
    elif entry["kind"] == "session":
        (root / TRASH_DIR / f"{entry['id']}{SESSION_DATA}").unlink()
        (root / TRASH_DIR / f"{entry['id']}.json").unlink(missing_ok=True)
    else:
        (root / TRASH_DIR / f"{entry['id']}.tar.gz").unlink()
        (root / TRASH_DIR / f"{entry['id']}.json").unlink(missing_ok=True)
    return entry
