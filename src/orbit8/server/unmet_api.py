"""Unmet requests over HTTP (#100).

    GET /jobs/{id}/unmet   this job's unmet requests (anyone on the job)
    GET /unmet             every job of the caller's organization, newest
                           first, with counts (leads)
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from fastapi import Depends, HTTPException, status

from .. import unmet
from ..controller import Job
from .pe_api import is_lead


def register(app, get_job, require_user, managed_roots) -> None:

    @app.get("/jobs/{job_id}/unmet", dependencies=[Depends(require_user)])
    def job_unmet(job: Job = Depends(get_job)) -> dict:
        entries = unmet.list_job(job.store.job_dir)
        return {"entries": entries, **unmet.summary(entries)}

    @app.get("/unmet", dependencies=[Depends(require_user)])
    def all_unmet(kind: Optional[str] = None, limit: int = 200,
                  user: Optional[str] = Depends(require_user),
                  roots: List[Path] = Depends(managed_roots)) -> dict:
        if not is_lead(user):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                "only a lead can read every job's requests")
        limit = max(1, min(limit, 1000))
        entries = [e for root in roots
                   for e in unmet.list_all(root, kind=kind, limit=limit)]
        entries.sort(key=lambda e: e.get("at", ""), reverse=True)
        entries = entries[:limit]
        return {"entries": entries, **unmet.summary(entries)}
