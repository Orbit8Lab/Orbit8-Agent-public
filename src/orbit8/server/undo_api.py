"""Undo a gate approval (#39): preview, then undo, one gate at a time.

Lead-only (`ORBIT8_PE_LEADS`, as in post-editing): an undo reverses what
a person signed. Refused while the pipeline is running the job.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import Depends, HTTPException, status
from pydantic import BaseModel

from ..actions import written_back
from ..controller import GATE_NAMES, Job
from ..rewind import UndoRefused
from ..step_rewind import plan_rewind, plan_undo_version
from . import action_http
from .pe_api import is_lead


class RewindIn(BaseModel):
    step: int
    reason: str


class ReasonIn(BaseModel):
    reason: str


class UndoIn(BaseModel):
    reason: str
    #: Only for an approval made before snapshots existed: removes the
    #: approval and archives later files, leaving the databases as they are.
    best_effort: bool = False


def register(app, get_job, require_user, run) -> None:

    def check_gate(gate: str) -> None:
        if gate not in GATE_NAMES:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                f"unknown gate {gate!r}")

    def post_edits(job: Job) -> List[Dict[str, Any]]:
        """The job's written-back PE sessions, with their decided edits."""
        return written_back(getattr(app.state, "pe_store", None), job.job_id)

    @app.get("/jobs/{job_id}/approvals/{gate}/undo-preview",
             dependencies=[Depends(require_user)])
    def undo_preview(gate: str, best_effort: bool = False,
                     job: Job = Depends(get_job),
                     user: Optional[str] = Depends(require_user)) -> dict:
        """What an undo would restore, archive and re-apply. `can_undo` is
        false with `refused` saying why (e.g. not the latest approval, or
        no snapshot without best_effort)."""
        check_gate(gate)
        base = {"gate": gate, "allowed": is_lead(user),
                "running": run.state(job.job_id).status == "running"}
        try:
            plan = job.undo_preview(gate, post_edits=post_edits(job),
                                    best_effort=best_effort)
        except UndoRefused as err:
            return {**base, "can_undo": False, "refused": str(err),
                    "snapshot": None}
        return {**base, "can_undo": True, "refused": None, **plan}

    @app.post("/jobs/{job_id}/approvals/{gate}/undo",
              dependencies=[Depends(require_user)])
    def undo(gate: str, body: UndoIn, job: Job = Depends(get_job),
             user: Optional[str] = Depends(require_user)) -> dict:
        check_gate(gate)
        if not is_lead(user):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                "only a lead can undo an approval")
        if not body.reason.strip():
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                "say why the approval is being undone")
        if run.state(job.job_id).status == "running":
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "the pipeline is running this job — undo "
                                "when it pauses at a gate")
        # job action `undo_approval` (#94): the same code the chat runs
        result = action_http.call(app, run, "undo_approval", job, {
            "gate": gate, "reason": body.reason,
            "best_effort": body.best_effort,
            "_post_edits": post_edits(job)}, user)
        from .app import _detail
        return {"job": _detail(job, run).model_dump(mode="json"),
                "revocation": result["record"]}

    # ------------------- go back to a step, undo a version (#72 step 2)

    def preview(job: Job, user: Optional[str], plan) -> dict:
        base = {"allowed": is_lead(user),
                "running": run.state(job.job_id).status == "running"}
        try:
            return {**base, "can": True, "refused": None,
                    **plan().public()}
        except UndoRefused as err:
            return {**base, "can": False, "refused": str(err)}

    def guard(job: Job, user: Optional[str], reason: str) -> None:
        if not is_lead(user):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                "only a lead can take a job back")
        if not reason.strip():
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                "say why the job is going back")
        if run.state(job.job_id).status == "running":
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "the pipeline is running this job; go back "
                                "when it stops")

    @app.get("/jobs/{job_id}/rewind/preview",
             dependencies=[Depends(require_user)])
    def rewind_preview(step: int, job: Job = Depends(get_job),
                       user: Optional[str] = Depends(require_user)) -> dict:
        """What going back to the start of `step` would redo, clear,
        archive and re-apply, with last time's AI use. `can` is false with
        `refused` saying why."""
        return preview(job, user, lambda: plan_rewind(
            job, step, post_edits=post_edits(job)))

    @app.post("/jobs/{job_id}/rewind", dependencies=[Depends(require_user)])
    def rewind_to_step(body: RewindIn, job: Job = Depends(get_job),
                       user: Optional[str] = Depends(require_user)) -> dict:
        guard(job, user, body.reason)
        result = action_http.call(app, run, "rewind_to_step", job, {
            "step": body.step, "reason": body.reason,
            "_post_edits": post_edits(job)}, user)
        from .app import _detail
        return {"job": _detail(job, run).model_dump(mode="json"),
                "rewind": result["record"]}

    @app.get("/jobs/{job_id}/versions/{n}/undo-preview",
             dependencies=[Depends(require_user)])
    def undo_version_preview(n: int, job: Job = Depends(get_job),
                             user: Optional[str] = Depends(require_user)
                             ) -> dict:
        return preview(job, user, lambda: plan_undo_version(
            job, n, post_edits=post_edits(job)))

    @app.post("/jobs/{job_id}/versions/{n}/undo",
              dependencies=[Depends(require_user)])
    def undo_version(n: int, body: ReasonIn, job: Job = Depends(get_job),
                     user: Optional[str] = Depends(require_user)) -> dict:
        guard(job, user, body.reason)
        result = action_http.call(app, run, "undo_version", job, {
            "version": n, "reason": body.reason,
            "_post_edits": post_edits(job)}, user)
        from .app import _detail
        return {"job": _detail(job, run).model_dump(mode="json"),
                "rewind": result["record"]}
