"""The job's status bar (#72 step 1): its timeline by source version and
stage, and each step's outputs as they were. Read-only."""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from fastapi import Depends, HTTPException, status
from fastapi.responses import FileResponse

from .. import outputs as job_outputs
from .. import timeline as tl
from ..controller import Job


def register(app, get_job, require_user,
             media_type: Callable[[Path], str]) -> None:

    @app.get("/jobs/{job_id}/timeline", dependencies=[Depends(require_user)])
    def get_timeline(job: Job = Depends(get_job)) -> dict:
        """One lane per source version; each stage with its runs (when,
        how long, outputs), its gate (who, when) and undone approvals,
        plus strings translated per language."""
        return tl.timeline(job)

    @app.get("/jobs/{job_id}/timeline/download",
             dependencies=[Depends(require_user)])
    def download_output(path: str, step: Optional[int] = None,
                        job: Job = Depends(get_job)) -> FileResponse:
        """A step's output as the step left it (`step` given), or, for a
        step from before the log, the job's file as it is now. Only paths
        the step logged, or files the job's Files tab would serve."""
        if step is not None:
            f = tl.output_copy(job, step, path)
        else:
            job_dir = job.store.job_dir.resolve()
            root = job.store.root.resolve().parent
            try:
                rel = (job_dir / path).resolve().relative_to(root).as_posix()
            except ValueError:
                rel = None
            f = (job_outputs.resolve_job_file(job_dir, root, rel)
                 if rel else None)
        if f is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such output")
        return FileResponse(f, media_type=media_type(f), filename=f.name)
