"""New versions of a job's sources and their review (#125, PR 1).

    GET    /jobs/{id}/drops                  every drop, and the open one
    POST   /jobs/{id}/drops                  upload a new version (files, note)
    GET    /jobs/{id}/drops/{n}/{bucket}     every entry of one bucket
    PUT    /jobs/{id}/drops/{n}/correct      re-pair strings, with a note
    PUT    /jobs/{id}/drops/{n}/confirm      the diff is right
    DELETE /jobs/{id}/drops/{n}              discard a drop under review

Nothing here calls a model or changes the job's strings. Confirming
starts the pipeline when the drop can apply now; applying it is the
pipeline's INGEST step (drop_apply).
"""
from __future__ import annotations

import shutil
from typing import Any, Dict, List, Optional

from fastapi import Depends, File, Form, HTTPException, UploadFile, status
from pydantic import BaseModel, Field

from .. import drops as dr
from ..controller import Job
from ..review import ReviewError


class DropsOut(BaseModel):
    drops: List[Dict[str, Any]] = Field(default_factory=list)
    open: Optional[Dict[str, Any]] = None
    can_receive: bool = False
    #: a confirmed drop not applied yet: {n, why} (why None: applying now)
    waiting: Optional[Dict[str, Any]] = None
    #: the round in progress, once a drop applied (drop_apply)
    round: Optional[Dict[str, Any]] = None


class PairIn(BaseModel):
    #: a key of the new version
    key: str
    #: changed | renamed (paired with `pair_with`) | added (unpaired)
    as_: str = Field(alias="as")
    pair_with: Optional[str] = None


class CorrectIn(BaseModel):
    note: str = ""
    pairs: List[PairIn] = Field(default_factory=list)


def register(app, get_job, require_user, run, save_upload) -> None:
    from . import sources_api

    def fail(err: Exception) -> HTTPException:
        return HTTPException(status.HTTP_409_CONFLICT, str(err))

    def idle(job: Job) -> None:
        if run.state(job.job_id).status == "running":
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "the job is running; wait for it to stop")

    @app.get("/jobs/{job_id}/drops", response_model=DropsOut,
             dependencies=[Depends(require_user)])
    def list_drops(job: Job = Depends(get_job)) -> DropsOut:
        return DropsOut(**dr.overview(job))

    @app.post("/jobs/{job_id}/drops", response_model=DropsOut,
              status_code=status.HTTP_201_CREATED,
              dependencies=[Depends(require_user)])
    async def receive_drop(files: List[UploadFile] = File(...),
                           note: str = Form(""),
                           job: Job = Depends(get_job),
                           user: Optional[str] = Depends(require_user)
                           ) -> DropsOut:
        """A new version of the job's sources: stored and compared with
        the current strings, then waits for a person's review."""
        idle(job)
        if not job.store.exists(1, "strings"):
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "the job has not read its sources yet: "
                                "change the files on Source files instead")
        if dr.open_drop(job) is not None:
            raise fail(ReviewError(
                f"drop {dr.open_drop(job)} is still waiting for review; "
                f"confirm or discard it first"))
        n = dr.next_number(job)
        target = dr.files_dir(job, n)
        try:
            paths, _skipped = await sources_api.receive(files, target,
                                                        save_upload)
            dr.receive(job, paths, by=user, note=note, n=n)
        except ReviewError as err:
            shutil.rmtree(target.parent, ignore_errors=True)
            raise fail(err)
        except HTTPException:
            shutil.rmtree(target.parent, ignore_errors=True)
            raise
        return DropsOut(**dr.overview(job))

    @app.get("/jobs/{job_id}/drops/{n}/{bucket}",
             dependencies=[Depends(require_user)])
    def drop_bucket(n: int, bucket: str,
                    job: Job = Depends(get_job)) -> List[Dict[str, Any]]:
        try:
            return dr.bucket(job, n, bucket)
        except ReviewError as err:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(err))

    @app.put("/jobs/{job_id}/drops/{n}/correct", response_model=DropsOut,
             dependencies=[Depends(require_user)])
    def correct_drop(n: int, body: CorrectIn, job: Job = Depends(get_job),
                     user: Optional[str] = Depends(require_user)) -> DropsOut:
        try:
            dr.correct(job, n, by=user, note=body.note,
                       pairs=[p.model_dump(by_alias=True) for p in body.pairs])
        except ReviewError as err:
            raise fail(err)
        return DropsOut(**dr.overview(job))

    @app.put("/jobs/{job_id}/drops/{n}/confirm", response_model=DropsOut,
             dependencies=[Depends(require_user)])
    def confirm_drop(n: int, job: Job = Depends(get_job),
                     user: Optional[str] = Depends(require_user)) -> DropsOut:
        from . import action_http
        action_http.call(app, run, "confirm_drop", job, {"drop": n}, user)
        return DropsOut(**dr.overview(job))

    @app.delete("/jobs/{job_id}/drops/{n}", response_model=DropsOut,
                dependencies=[Depends(require_user)])
    def discard_drop(n: int, job: Job = Depends(get_job),
                     user: Optional[str] = Depends(require_user)) -> DropsOut:
        try:
            dr.discard(job, n, by=user)
        except ReviewError as err:
            raise fail(err)
        dr.remove_files(job, n)
        return DropsOut(**dr.overview(job))
