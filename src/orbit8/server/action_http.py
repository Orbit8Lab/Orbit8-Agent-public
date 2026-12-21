"""The web side of job actions (#94): build the context an action needs
from the request, and turn `ActionError` into the HTTP status it names."""
from __future__ import annotations

from typing import Optional

from fastapi import HTTPException

from .. import actions
from ..controller import Job
from .pe_api import is_lead


def context(app, run, job: Job, user: Optional[str]) -> actions.ActionContext:
    job_id = job.job_id
    return actions.ActionContext(
        by=user, is_lead=is_lead(user),
        start_task=lambda label, task: run.start_task(job_id, label, task),
        start_pipeline=lambda: run.start(job_id),
        pe_store=getattr(app.state, "pe_store", None),
        running=run.state(job_id).status == "running")


def call(app, run, name: str, job: Job, args: dict,
         user: Optional[str]) -> dict:
    try:
        return actions.run(name, job, args, context(app, run, job, user))
    except actions.ActionError as err:
        raise HTTPException(err.status, str(err)) from None
