"""Client LQA rules (#103): propose from a request or a wrong finding,
correct, confirm for the job or the client, discard, switch off.

Proposing and correcting call the AI once (none in dry run: a plain
reading, marked so the person checks it). Confirming and switching are
lead-only (`ORBIT8_PE_LEADS`): a client rule changes every later LQA.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import Depends, HTTPException, status
from pydantic import BaseModel

from .. import lqa_rules
from ..controller import Job
from .pe_api import is_lead


class ProposeIn(BaseModel):
    request: str
    locale: Optional[str] = None


class FromFindingIn(BaseModel):
    locale: str
    uid: str
    finding: Dict[str, Any]
    reason: str


class CorrectIn(BaseModel):
    note: str = ""
    #: uids of samples that should not match
    wrong: List[str] = []


class ConfirmIn(BaseModel):
    scope: str = "job"


class SwitchIn(BaseModel):
    on: bool


def register(app, get_job, require_user, run) -> None:

    def provider(job: Job, locale: Optional[str] = None):
        factory = run._provider_factory()
        if factory is None:
            return None
        locales = job._intake().target_locales
        return factory(locale or (locales[0] if locales else "en"))

    def call(fn):
        try:
            return fn()
        except lqa_rules.RuleError as err:
            raise HTTPException(status.HTTP_409_CONFLICT, str(err))
        except RuntimeError as err:          # the AI's answer did not parse
            raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                                f"the AI could not write the rule: {err}")

    def lead(user: Optional[str]) -> None:
        if not is_lead(user):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                "only a lead can decide a client rule")

    def out(job: Job, rule=None) -> dict:
        body = lqa_rules.overview(job)
        if rule is not None:
            body["rule"] = rule.model_dump(mode="json")
        return body

    @app.get("/jobs/{job_id}/lqa/rules", dependencies=[Depends(require_user)])
    def list_rules(job: Job = Depends(get_job)) -> dict:
        return out(job)

    @app.post("/jobs/{job_id}/lqa/rules",
              dependencies=[Depends(require_user)])
    def propose(body: ProposeIn, job: Job = Depends(get_job),
                user: Optional[str] = Depends(require_user)) -> dict:
        """A rule from a request in words, with sample matches."""
        rule = call(lambda: lqa_rules.propose(
            job, body.request, by=user, locale=body.locale,
            provider=provider(job, body.locale)))
        return out(job, rule)

    @app.post("/jobs/{job_id}/lqa/rules/from-finding",
              dependencies=[Depends(require_user)])
    def from_finding(body: FromFindingIn, job: Job = Depends(get_job),
                     user: Optional[str] = Depends(require_user)) -> dict:
        """A suppress rule from a finding a person says is wrong."""
        if body.locale not in job._intake().target_locales:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                f"{body.locale!r} is not a target language")
        rule = call(lambda: lqa_rules.propose_from_finding(
            job, body.locale, body.uid, body.finding, body.reason, by=user,
            provider=provider(job, body.locale)))
        return out(job, rule)

    @app.put("/jobs/{job_id}/lqa/rules/{rid}/correct",
             dependencies=[Depends(require_user)])
    def correct(rid: str, body: CorrectIn, job: Job = Depends(get_job),
                user: Optional[str] = Depends(require_user)) -> dict:
        rule = call(lambda: lqa_rules.correct(
            job, rid, by=user, note=body.note, wrong=body.wrong,
            provider=provider(job) if body.note.strip() else None))
        return out(job, rule)

    @app.put("/jobs/{job_id}/lqa/rules/{rid}/confirm",
             dependencies=[Depends(require_user)])
    def confirm(rid: str, body: ConfirmIn, job: Job = Depends(get_job),
                user: Optional[str] = Depends(require_user)) -> dict:
        lead(user)
        rule = call(lambda: lqa_rules.confirm(job, rid, by=user,
                                              scope=body.scope))
        return out(job, rule)

    @app.put("/jobs/{job_id}/lqa/rules/{rid}/discard",
             dependencies=[Depends(require_user)])
    def discard(rid: str, job: Job = Depends(get_job),
                user: Optional[str] = Depends(require_user)) -> dict:
        rule = call(lambda: lqa_rules.discard(job, rid, by=user))
        return out(job, rule)

    @app.put("/jobs/{job_id}/lqa/rules/{rid}/switch",
             dependencies=[Depends(require_user)])
    def switch(rid: str, body: SwitchIn, job: Job = Depends(get_job),
               user: Optional[str] = Depends(require_user)) -> dict:
        lead(user)
        rule = call(lambda: lqa_rules.switch(job, rid, on=body.on))
        return out(job, rule)
