"""Source issues (source_issues.py): queries on the client's source text —
raise, list, confirm or dismiss suggestions, merge, answer or resolve —
and the client's workbook out and back in."""
from __future__ import annotations

from typing import List, Optional

from fastapi import Depends, File, HTTPException, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field

from .. import source_issues as si
from ..controller import Job
from . import action_http

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAX_UPLOAD = 20 * 1024 * 1024


class RaiseIn(BaseModel):
    category: str
    #: the question for the client (`note` is its older name)
    question: str = ""
    note: str = ""
    #: one string (older callers), several, or every string using a term
    uid: Optional[str] = None
    uids: List[str] = Field(default_factory=list)
    term: Optional[str] = None
    title: str = ""
    handling: str = ""
    priority: Optional[str] = None
    suggested_fix: str = ""
    locale: Optional[str] = None


class UpdateIn(BaseModel):
    status: Optional[str] = None
    answer: Optional[str] = None
    question: Optional[str] = None
    note: Optional[str] = None
    category: Optional[str] = None
    priority: Optional[str] = None
    title: Optional[str] = None
    handling: Optional[str] = None
    add_uids: List[str] = Field(default_factory=list)
    remove_instances: List[str] = Field(default_factory=list)


class MergeIn(BaseModel):
    into: str


class DetectIn(BaseModel):
    #: false: the rules only (free, instant)
    ai: bool = True


def call(fn):
    try:
        return fn()
    except si.IssueError as err:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            str(err)) from None


def raise_from(job, body: RaiseIn, user: Optional[str]) -> dict:
    uids = list(body.uids)
    term = body.term
    if body.uid:
        if body.uid.startswith("term:"):
            term = term or body.uid[len("term:"):]
        else:
            uids.insert(0, body.uid)
    return call(lambda: si.raise_query(
        job, category=body.category, question=body.question or body.note,
        by=user, uids=uids, term=term, title=body.title,
        handling=body.handling, priority=body.priority,
        suggested_fix=body.suggested_fix, locale=body.locale))


def register(app, get_job, require_user, run) -> None:

    @app.get("/jobs/{job_id}/source-issues",
             dependencies=[Depends(require_user)])
    def list_issues(uids: Optional[str] = None,
                    job: Job = Depends(get_job)) -> dict:
        """Every query with counts by status; `uids` (comma-separated)
        also groups them by string, for the post-editor."""
        out = si.overview(job)
        if uids:
            out["by_uid"] = si.for_uids(job, uids.split(","))
        return out

    @app.post("/jobs/{job_id}/source-issues",
              status_code=status.HTTP_201_CREATED,
              dependencies=[Depends(require_user)])
    def raise_issue(body: RaiseIn, job: Job = Depends(get_job),
                    user: Optional[str] = Depends(require_user)) -> dict:
        """A query on one string (`uid`), several (`uids`) or every string
        using a glossary term (`term`); it goes to the client (open)."""
        return raise_from(job, body, user)

    @app.put("/jobs/{job_id}/source-issues/{iid}",
             dependencies=[Depends(require_user)])
    def update_issue(iid: str, body: UpdateIn, job: Job = Depends(get_job),
                     user: Optional[str] = Depends(require_user)) -> dict:
        """Edit, confirm (status open), dismiss, answer or resolve."""
        return call(lambda: si.update(
            job, iid, by=user, status=body.status, answer=body.answer,
            question=body.question, note=body.note, category=body.category,
            priority=body.priority, title=body.title, handling=body.handling,
            add_uids=body.add_uids, remove_instances=body.remove_instances))

    @app.post("/jobs/{job_id}/source-issues/detect",
              status_code=status.HTTP_202_ACCEPTED,
              dependencies=[Depends(require_user)])
    def detect(body: DetectIn, job: Job = Depends(get_job),
               user: Optional[str] = Depends(require_user)) -> dict:
        """Check the source again, in the background: what is found is
        suggested; strings already raised or dismissed are skipped."""
        if not job.store.exists(1, "uniques"):
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "the sources have not been read yet")
        return action_http.call(app, run, "check_source", job,
                                {"ai": body.ai}, user)

    @app.post("/jobs/{job_id}/source-issues/{iid}/merge",
              dependencies=[Depends(require_user)])
    def merge_issue(iid: str, body: MergeIn, job: Job = Depends(get_job),
                    user: Optional[str] = Depends(require_user)) -> dict:
        """Move this query's strings into another; this one is closed."""
        return call(lambda: si.merge(job, iid, body.into, by=user))

    @app.get("/jobs/{job_id}/source-issues/export",
             dependencies=[Depends(require_user)])
    def export(lang: Optional[str] = None,
               job: Job = Depends(get_job)) -> Response:
        """The client's workbook (xlsx); `lang` zh|en, else by the
        source language."""
        return Response(si.query_sheet(job, lang), media_type=XLSX, headers={
            "Content-Disposition":
                f'attachment; filename="{job.job_id}-source-queries.xlsx"'})

    @app.post("/jobs/{job_id}/source-issues/import",
              dependencies=[Depends(require_user)])
    async def import_sheet(file: UploadFile = File(...),
                           job: Job = Depends(get_job),
                           user: Optional[str] = Depends(require_user)
                           ) -> dict:
        """The client's returned workbook: their replies, release-scope
        choices and revision confirmations."""
        data = await file.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE,
                                "the workbook is over 20 MB")
        counts = call(lambda: si.import_answers(job, data, by=user))
        return {**counts, **si.overview(job)}
