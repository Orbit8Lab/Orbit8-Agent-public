"""Source analysis review over HTTP (#66).

    GET  /jobs/{id}/source-analysis              report, settings, history
    GET  /jobs/{id}/source-analysis/strings      filtered, paged strings
    POST /jobs/{id}/source-analysis/labels       set the type of a selection
    PUT  /jobs/{id}/source-analysis/style-brief  edit the style brief
    PUT  /jobs/{id}/source-analysis/settings     review on/off, reviewer

Reading is open to anyone signed in. Corrections are made by the assigned
reviewer or a lead; settings by a lead. The review itself is approved as
gate SA through POST /jobs/{id}/approve.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import Depends, HTTPException, status
from pydantic import BaseModel, Field

from .. import source_analysis as sa
from ..controller import Job
from ..schemas import Domain, StyleBrief
from . import action_http
from .pe_api import is_lead


class Selection(BaseModel):
    type: Optional[str] = None
    source: Optional[str] = None
    key_prefix: Optional[str] = None
    file: Optional[str] = None
    q: Optional[str] = None
    uids: Optional[List[str]] = None


class RelabelIn(BaseModel):
    #: The type every selected string gets.
    domain: str
    selection: Selection = Field(default_factory=Selection)
    note: str = ""


class ReclassifyIn(BaseModel):
    selection: Selection = Field(default_factory=Selection)
    #: Also re-judge strings a person corrected (off by default).
    include_human: bool = False


class SettingsIn(BaseModel):
    enabled: Optional[bool] = None
    reviewer: Optional[str] = None


def register(app, get_job, require_user, run) -> None:

    def settings(job: Job) -> dict:
        return dict(job.control.get("source_review")
                    or {"enabled": False, "reviewer": None})

    def can_edit(job: Job, user: Optional[str]) -> bool:
        return is_lead(user) or (bool(user)
                                 and user == settings(job).get("reviewer"))

    def require_editor(job: Job, user: Optional[str]) -> None:
        if not can_edit(job, user):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "only the assigned reviewer or a lead can change this")

    def require_classified(job: Job) -> None:
        if not job.store.exists(2, "domain_labels"):
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "source analysis has not run yet")

    def require_idle(job: Job) -> None:
        if run.state(job.job_id).status == "running":
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "the job is running; wait for it to stop")

    def overview(job: Job, user: Optional[str]) -> dict:
        report = None
        if job.store.exists(2, "domain_labels"):
            report = (job.store.read(2, "source_report", sa.SourceReport)
                      if job.store.exists(2, "source_report")
                      else sa.build_report(job)).model_dump(mode="json")
        stage = job.derive()
        return {"settings": settings(job), "can_edit": can_edit(job, user),
                "is_lead": is_lead(user),
                "pending": stage.gate == "SA", "approved": job.approved("SA"),
                "approval": job.control["approvals"].get("SA"),
                "report": report, "corrections": sa.corrections(job),
                "types": [d.value for d in Domain],
                "style_brief_editable": not translation_started(job)}

    def translation_started(job: Job) -> bool:
        locales = job._intake().target_locales
        return bool(locales) and job.store.find_attempt(
            4, f"run_summary.pilot.{locales[0]}") is not None

    @app.get("/jobs/{job_id}/source-analysis",
             dependencies=[Depends(require_user)])
    def get_overview(job: Job = Depends(get_job),
                     user: Optional[str] = Depends(require_user)) -> dict:
        return overview(job, user)

    @app.get("/jobs/{job_id}/source-analysis/strings",
             dependencies=[Depends(require_user)])
    def get_strings(type: Optional[str] = None, source: Optional[str] = None,
                    key_prefix: Optional[str] = None,
                    file: Optional[str] = None, q: Optional[str] = None,
                    offset: int = 0, limit: int = 50,
                    job: Job = Depends(get_job)) -> Dict[str, Any]:
        require_classified(job)
        rows = sa.select(sa.strings(job), type=type, source=source,
                         key_prefix=key_prefix, file=file, q=q)
        limit = max(1, min(limit, 500))
        return {"total": len(rows), "offset": offset,
                "items": rows[offset:offset + limit]}

    @app.post("/jobs/{job_id}/source-analysis/labels",
              dependencies=[Depends(require_user)])
    def set_labels(body: RelabelIn, job: Job = Depends(get_job),
                   user: Optional[str] = Depends(require_user)) -> dict:
        require_editor(job, user)
        require_classified(job)
        require_idle(job)
        if body.domain not in {d.value for d in Domain}:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                f"unknown type {body.domain!r}")
        chosen = body.selection.model_dump(exclude_none=True)
        if not chosen:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                "select strings first (a filter or uids)")
        result = action_http.call(app, run, "relabel", job, {
            "type": body.domain, "filter": chosen, "note": body.note}, user)
        return {"selected": result["selected"], "changed": result["changed"],
                **overview(job, user)}

    @app.post("/jobs/{job_id}/source-analysis/reclassify",
              status_code=status.HTTP_202_ACCEPTED,
              dependencies=[Depends(require_user)])
    def reclassify(body: ReclassifyIn, job: Job = Depends(get_job),
                   user: Optional[str] = Depends(require_user)) -> dict:
        """Ask the AI to classify the selected strings again (#91), in the
        background with live progress. Other labels are kept, and people's
        corrections too unless `include_human`."""
        require_editor(job, user)
        require_classified(job)
        chosen = body.selection.model_dump(exclude_none=True)
        if not chosen:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                "select strings first (a filter or uids)")
        args = {"scope": "filter", "filter": chosen,
                "include_human": body.include_human}
        result = action_http.call(app, run, "reclassify", job, args, user)
        return {**result, "ai_calls": -(-result["count"] // 40)}

    @app.put("/jobs/{job_id}/source-analysis/style-brief",
             dependencies=[Depends(require_user)])
    def put_style_brief(body: StyleBrief, job: Job = Depends(get_job),
                        user: Optional[str] = Depends(require_user)) -> dict:
        require_editor(job, user)
        require_idle(job)
        if translation_started(job):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "translation has started; the style brief it used is kept")
        job.store.write(2, "style_brief", body,
                        produced_by=f"human:{user or 'anonymous'}")
        if job.store.exists(2, "domain_labels"):
            sa.refresh_report(job)
        return overview(job, user)

    @app.put("/jobs/{job_id}/source-analysis/settings",
             dependencies=[Depends(require_user)])
    def put_settings(body: SettingsIn, job: Job = Depends(get_job),
                     user: Optional[str] = Depends(require_user)) -> dict:
        if not is_lead(user):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                "only a lead can change the review settings")
        require_idle(job)
        current = settings(job)
        if body.enabled is not None and body.enabled != current["enabled"]:
            if job.store.exists(3, "glossary_delta"):
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "the glossary step has started; the review can no "
                    "longer be turned on or off")
            current["enabled"] = body.enabled
        if body.reviewer is not None:
            current["reviewer"] = body.reviewer.strip() or None
        control = job.control
        control["source_review"] = current
        job.store.save_control(control)
        if current["enabled"] and job.derive().phase == "CONTEXT":
            run.start(job.job_id)          # build the report if missing
        return overview(job, user)
