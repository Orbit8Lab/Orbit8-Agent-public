"""Gaps and stage facts over HTTP (#91).

    GET  /jobs/{id}/stages      gaps + a few numbers per stage (the drawer)
    POST /jobs/{id}/gaps/fix    fix one gap, touching only its strings

Fixes that call the AI run in the background in the job's run slot, with
live progress (#89). Fixing is a lead's action, like re-running LQA.
"""
from __future__ import annotations

from typing import Optional

from fastapi import Depends, status
from pydantic import BaseModel

from .. import gaps as gp
from ..controller import Job
from . import action_http


class FixIn(BaseModel):
    kind: str
    locale: Optional[str] = None


def register(app, get_job, require_user, run) -> None:

    @app.get("/jobs/{job_id}/stages", dependencies=[Depends(require_user)])
    def stages(job: Job = Depends(get_job)) -> dict:
        return {"gaps": gp.compute(job), "facts": gp.stage_facts(job)}

    @app.post("/jobs/{job_id}/gaps/fix", status_code=status.HTTP_202_ACCEPTED,
              dependencies=[Depends(require_user)])
    def fix(body: FixIn, job: Job = Depends(get_job),
            user: Optional[str] = Depends(require_user)) -> dict:
        """Fix one gap, touching only its strings (job action `fix_gap`)."""
        result = action_http.call(app, run, "fix_gap", job,
                                  body.model_dump(), user)
        return {**result, "count": result.get("count")
                or len(gp.fix_uids(job, body.kind, body.locale)
                       if body.kind != "unclassified" else [])}
