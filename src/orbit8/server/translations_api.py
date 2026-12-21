"""Read-only translations (translations_view.py): a job's glossary terms
in any version, and its translated strings, filtered and paged. Nothing
is created or locked — post-editing is where they change."""
from __future__ import annotations

from typing import Optional

from fastapi import Depends, HTTPException, Query, status

from .. import translations_view as tv
from ..controller import Job
from .glossary_history_api import check_locale


def register(app, get_job, require_user) -> None:

    @app.get("/jobs/{job_id}/glossary/terms",
             dependencies=[Depends(require_user)])
    def glossary_terms(locale: str, version: Optional[int] = None,
                       job: Job = Depends(get_job)) -> dict:
        """Every term of the glossary in use (or of `version`)."""
        try:
            return tv.glossary_terms(job, check_locale(job, locale), version)
        except tv.ViewError as err:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(err)) from None

    @app.get("/jobs/{job_id}/strings", dependencies=[Depends(require_user)])
    def job_strings(locale: str, q: str = "",
                    status_filter: str = Query("", alias="status"),
                    resolution: str = "", has_findings: bool = False,
                    breaks_glossary: bool = False, term: str = "",
                    offset: int = 0, limit: int = 100,
                    job: Job = Depends(get_job)) -> dict:
        """The job's strings in `locale` with their current translation,
        how it came about, LQA findings and glossary breaches."""
        try:
            return tv.strings(job, check_locale(job, locale), q=q,
                              status=status_filter, resolution=resolution,
                              has_findings=has_findings,
                              breaks_glossary=breaks_glossary, term=term,
                              offset=offset, limit=limit)
        except tv.ViewError as err:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(err)) from None
