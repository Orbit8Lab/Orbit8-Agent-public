"""Template library over HTTP (#56): list, download, upload a new version,
restore an earlier one, reset to the built-in.

Anyone signed in may list and download. Changing a template is a lead's
action (the same rule as post-editing): a template steers every job that
uses it. The library is always the caller's organization's (#154): a
`tenant_id` parameter, which older clients send, is ignored.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ..template_library import (MAX_BYTES, TemplateError, TemplateLibrary,
                                UnknownTemplate)
from .pe_api import is_lead


class TemplatesOut(BaseModel):
    tenant_id: str
    #: Whether this user may upload, restore and reset.
    editable: bool
    templates: List[Dict[str, Any]] = Field(default_factory=list)


def register(app, require_user, require_principal, tenant_root) -> None:

    def library(principal=Depends(require_principal),
                root: Path = Depends(tenant_root)) -> TemplateLibrary:
        """The caller's organization's library, rooted where its jobs read
        templates from (their jobs root, see intake_agent)."""
        try:
            return TemplateLibrary(root, principal.tenant_id)
        except TemplateError as err:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(err)) from None

    def describe(lib: TemplateLibrary, template_id: str) -> dict:
        try:
            return lib.describe(template_id)
        except UnknownTemplate:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                f"no template {template_id!r}") from None

    def require_lead(user: Optional[str]) -> None:
        if not is_lead(user):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                "only a lead can change templates")

    @app.get("/templates", response_model=TemplatesOut,
             dependencies=[Depends(require_user)])
    def list_templates(user: Optional[str] = Depends(require_user),
                       lib: TemplateLibrary = Depends(library)):
        return TemplatesOut(tenant_id=lib.tenant_id, editable=is_lead(user),
                            templates=lib.list())

    @app.get("/templates/{template_id}",
             dependencies=[Depends(require_user)])
    def get_template(template_id: str,
                     lib: TemplateLibrary = Depends(library)) -> dict:
        return describe(lib, template_id)

    @app.get("/templates/{template_id}/download",
             dependencies=[Depends(require_user)])
    def download(template_id: str, version: str = "current",
                 lib: TemplateLibrary = Depends(library)) -> Response:
        describe(lib, template_id)
        try:
            item = lib.download(template_id, version)
        except TemplateError as err:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(err)) from None
        # RFC 5987: the names are often Chinese.
        disposition = f"attachment; filename*=UTF-8''{quote(item.filename)}"
        return Response(item.data, media_type=item.media_type, headers={
            "Content-Disposition": disposition,
            "X-Template-Source": item.source,
            "X-Template-Version": str(item.version)})

    @app.post("/templates/{template_id}",
              status_code=status.HTTP_201_CREATED,
              dependencies=[Depends(require_user)])
    async def upload(template_id: str, file: UploadFile = File(...),
                     note: str = Form(""),
                     user: Optional[str] = Depends(require_user),
                     lib: TemplateLibrary = Depends(library)) -> dict:
        require_lead(user)
        template = describe(lib, template_id)
        limit = MAX_BYTES[template["kind"]]
        data = await file.read(limit + 1)
        if len(data) > limit:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE,
                                f"the file is larger than {limit // 1024} KB")
        try:
            lib.upload(template_id, file.filename or "", data, by=user,
                       note=note)
        except TemplateError as err:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                str(err)) from None
        return lib.describe(template_id)

    @app.post("/templates/{template_id}/restore",
              dependencies=[Depends(require_user)])
    def restore(template_id: str, version: int = Form(...),
                user: Optional[str] = Depends(require_user),
                lib: TemplateLibrary = Depends(library)) -> dict:
        require_lead(user)
        describe(lib, template_id)
        try:
            lib.restore(template_id, version, by=user)
        except TemplateError as err:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(err)) from None
        return lib.describe(template_id)

    @app.delete("/templates/{template_id}/override",
                dependencies=[Depends(require_user)])
    def reset(template_id: str,
              user: Optional[str] = Depends(require_user),
              lib: TemplateLibrary = Depends(library)) -> dict:
        require_lead(user)
        describe(lib, template_id)
        if not lib.reset(template_id, by=user):
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                f"{template_id} already uses the built-in")
        return lib.describe(template_id)
