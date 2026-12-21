"""Run LQA again (#80) over HTTP.

`POST /jobs/{id}/lqa/rerun` starts the re-run in the background, in the
job's run slot (it never overlaps the pipeline). Progress and the result
(attempt, counts, bug report paths) appear on `GET /jobs/{id}` as the
run's progress; the bug report also lists under the job's files.
"""
from __future__ import annotations

from typing import Optional

from fastapi import Depends, status
from pydantic import BaseModel

from .. import lqa_rerun
from ..controller import Job
from . import action_http


class RerunIn(BaseModel):
    locale: str
    #: post-edited | pe | all
    scope: str = "post-edited"
    #: Classify the domains again first (#38).
    reclassify: bool = False


def register(app, get_job, require_user, run) -> None:

    @app.post("/jobs/{job_id}/lqa/rerun", status_code=status.HTTP_202_ACCEPTED,
              dependencies=[Depends(require_user)])
    def rerun(body: RerunIn, job: Job = Depends(get_job),
              user: Optional[str] = Depends(require_user)) -> dict:
        """Run LQA again (job action `rerun_lqa`)."""
        result = action_http.call(app, run, "rerun_lqa", job,
                                  body.model_dump(), user)
        return {**result, "scopes": lqa_rerun.SCOPES}
