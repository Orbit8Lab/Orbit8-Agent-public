"""The trash for deleted jobs and post-editing sessions over HTTP.
Lead-only, like deleting.

    GET    /trash                    entries, newest first
    POST   /trash/{entry_id}/restore the job comes back, sessions and all
                                     (a session entry: that session)
    DELETE /trash/{entry_id}         gone for good

Deleting a job (DELETE /jobs/{id}, in app.py) or a session (DELETE
/pe/sessions/{id}, in pe_api.py) is what fills it. Each
organization has its own trash, in its own jobs root (#154).
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from fastapi import Depends, HTTPException, status
from pydantic import BaseModel

from .. import trash
from ..controller import Job
from ..pe.store import Conflict
from .pe_api import is_lead


class TrashEntry(BaseModel):
    id: str
    job_id: str
    #: "archive" (compressed, with its post-editing sessions), "folder"
    #: (deleted before the trash: moved aside, sessions already gone) or
    #: "session" (one post-editing session; `job_id` is its job's).
    kind: str
    game: Optional[str] = None
    tenant_id: Optional[str] = None
    deleted_by: Optional[str] = None
    deleted_at: Optional[str] = None
    size_bytes: int = 0
    original_bytes: int = 0
    pe_sessions: Optional[int] = None
    #: Session entries only.
    session_id: Optional[str] = None
    title: Optional[str] = None
    locale: Optional[str] = None
    session_kind: Optional[str] = None
    status: Optional[str] = None
    segment_count: Optional[int] = None
    decided: Optional[int] = None
    #: A standalone file session (no job behind it).
    standalone: bool = False


def describe(job: Job, intake_field) -> dict:
    """What the trash shows for a job: read while it is still a job."""
    return {"game": intake_field(job, "game"),
            "tenant_id": job.control.get("tenant_id", "default")}


def register(app, require_user, managed_roots, detail, intake_field) -> None:
    """`managed_roots`: a dependency giving the jobs roots whose trash the
    caller manages — their organization's, or every one for the operator
    (who can delete a client's job, so must be able to restore it)."""

    def folder_about(folder: Path) -> dict:
        return describe(Job(folder.parent, folder.name), intake_field)

    def require_lead(user: Optional[str], what: str) -> None:
        if not is_lead(user):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                f"only a lead can {what}")

    def holding(roots: List[Path], entry_id: str) -> Path:
        """The root whose trash holds `entry_id` (404 if none of them)."""
        for root in roots:
            if any(e["id"] == entry_id
                   for e in trash.list_trash(root, describe=folder_about)):
                return root
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            f"no such trash entry: {entry_id}")

    @app.get("/trash", response_model=List[TrashEntry],
             dependencies=[Depends(require_user)])
    def list_trash(user: Optional[str] = Depends(require_user),
                   roots: List[Path] = Depends(managed_roots)):
        require_lead(user, "see the trash")
        entries = [e for root in roots
                   for e in trash.list_trash(root, describe=folder_about)]
        entries.sort(key=lambda e: e.get("deleted_at") or "", reverse=True)
        return entries

    @app.post("/trash/{entry_id}/restore",
              dependencies=[Depends(require_user)])
    def restore(entry_id: str, user: Optional[str] = Depends(require_user),
                roots: List[Path] = Depends(managed_roots)):
        require_lead(user, "restore from the trash")
        root = holding(roots, entry_id)
        entry = trash.get_entry(root, entry_id, describe=folder_about)
        try:
            job_id = trash.restore(root, entry_id,
                                   store=app.state.pe_store,
                                   describe=folder_about)
        except trash.NotInTrash as err:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(err))
        except (trash.CannotRestore, Conflict) as err:
            raise HTTPException(status.HTTP_409_CONFLICT, str(err))
        if entry["kind"] == "session":
            return {"kind": "session", "job_id": job_id,
                    "session_id": entry["session_id"],
                    "standalone": bool(entry.get("standalone"))}
        return detail(Job(root, job_id))

    @app.delete("/trash/{entry_id}", status_code=status.HTTP_204_NO_CONTENT,
                dependencies=[Depends(require_user)])
    def purge(entry_id: str,
              user: Optional[str] = Depends(require_user),
              roots: List[Path] = Depends(managed_roots)) -> None:
        require_lead(user, "empty the trash")
        root = holding(roots, entry_id)
        try:
            trash.purge(root, entry_id, describe=folder_about)
        except trash.NotInTrash as err:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(err))
