"""Glossary history (glossary_history.py, glossary_log.py): a job's frozen
glossary versions, what changed between two, one term across them, the
activity log, and the locked-term changes a later G1 waits on.

Restoring terms opens a post-editing session, so it lives with them
(pe_api: POST /jobs/{id}/glossary/restore)."""
from __future__ import annotations

from typing import Optional

from fastapi import Depends, HTTPException, Query, status
from pydantic import BaseModel

from .. import glossary_history as gh
from .. import glossary_log
from ..controller import Job


class DecisionIn(BaseModel):
    locale: str
    term: str
    #: keep (the locked rendering) | accept (the change)
    decision: str


def check_locale(job: Job, locale: str) -> str:
    """One of the job's target languages (they become file names)."""
    if locale not in job._intake().target_locales:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"{locale!r} is not a target locale of this job")
    return locale


def register(app, get_job, require_user) -> None:

    def refused(err: Exception) -> HTTPException:
        return HTTPException(status.HTTP_409_CONFLICT, str(err))

    @app.get("/jobs/{job_id}/glossary/versions",
             dependencies=[Depends(require_user)])
    def glossary_versions(locale: str, job: Job = Depends(get_job)) -> list:
        """Every frozen version of `locale`, newest first: when, who, why
        (G1 or a glossary session), how many terms, changes from the one
        before."""
        return gh.versions(job, check_locale(job, locale))

    @app.get("/jobs/{job_id}/glossary/diff",
             dependencies=[Depends(require_user)])
    def glossary_diff(locale: str, older: int = Query(..., alias="from"),
                      newer: int = Query(..., alias="to"),
                      job: Job = Depends(get_job)) -> dict:
        """Terms added, removed and changed from version `from` to `to`."""
        try:
            return gh.diff(job, check_locale(job, locale), older, newer)
        except gh.HistoryError as err:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(err)) from None

    @app.get("/jobs/{job_id}/glossary/term-history",
             dependencies=[Depends(require_user)])
    def glossary_term_history(locale: str, term: str,
                              job: Job = Depends(get_job)) -> list:
        """One term in every version, oldest first."""
        try:
            return gh.term_history(job, check_locale(job, locale), term)
        except gh.HistoryError as err:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(err)) from None

    @app.get("/jobs/{job_id}/glossary/log",
             dependencies=[Depends(require_user)])
    def glossary_activity(locale: Optional[str] = None,
                          job: Job = Depends(get_job)) -> list:
        """What happened to the glossary, newest first: time, person,
        action. Versions made before the log existed are listed from
        their own record (`from_record`)."""
        if locale is not None:
            check_locale(job, locale)
        events = glossary_log.read(job, locale=locale)
        logged = {(e.get("locale"), e.get("version")) for e in events
                  if e["action"] in ("version_frozen", "version_written")}
        locales = [locale] if locale else job._intake().target_locales
        for loc in locales:
            for v in gh.versions(job, loc):
                if (loc, f"v{v['version']}") in logged:
                    continue
                events.append({
                    "at": v["at"], "by": v["approved_by"], "locale": loc,
                    "action": ("version_written" if v["made_by"] == "post-edit"
                               else "version_frozen"),
                    "version": f"v{v['version']}",
                    "session_id": v["session_id"], "from_record": True})
        events.sort(key=lambda e: e.get("at") or "", reverse=True)
        return [{**e, "label": glossary_log.ACTIONS.get(e["action"],
                                                        e["action"])}
                for e in events]

    @app.get("/jobs/{job_id}/glossary/locked-changes",
             dependencies=[Depends(require_user)])
    def glossary_locked_changes(job: Job = Depends(get_job)) -> list:
        """Locked terms the pending G1 would change, with any decision."""
        return gh.all_locked_changes(job)

    @app.post("/jobs/{job_id}/glossary/locked-changes",
              dependencies=[Depends(require_user)])
    def decide_locked_change(body: DecisionIn, job: Job = Depends(get_job),
                             user: Optional[str] = Depends(require_user)
                             ) -> dict:
        """Keep the locked rendering (written back to the staged glossary)
        or accept the change. Leads only: it decides what G1 freezes."""
        from .pe_api import is_lead
        if not is_lead(user):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                "only a lead can keep or accept a locked "
                                "term change")
        try:
            decision = gh.decide(job, check_locale(job, body.locale),
                                 body.term, body.decision, user)
        except gh.HistoryError as err:
            raise refused(err) from None
        return {"decision": decision,
                "changes": gh.locked_changes(job, body.locale)}
