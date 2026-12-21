"""The pilot's strings for G2: on the page, and as a review workbook."""
from __future__ import annotations

from fastapi import Depends
from fastapi.responses import Response

from .. import pilot_review
from ..controller import Job

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def register(app, get_job, require_user) -> None:

    @app.get("/jobs/{job_id}/pilot", dependencies=[Depends(require_user)])
    def pilot(job: Job = Depends(get_job)) -> dict:
        """Each language's pilot strings with their outcome, checker notes
        and glossary terms, plus counts; `waiting` lists the languages
        whose pilot has not run."""
        return pilot_review.review(job)

    @app.get("/jobs/{job_id}/pilot/export",
             dependencies=[Depends(require_user)])
    def export(job: Job = Depends(get_job)) -> Response:
        """The pilot review workbook (xlsx), built from the strings as
        they are now."""
        return Response(pilot_review.workbook(job), media_type=XLSX, headers={
            "Content-Disposition":
                f'attachment; filename="{job.job_id}-pilot-review.xlsx"'})
