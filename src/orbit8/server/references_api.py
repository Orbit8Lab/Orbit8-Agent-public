"""Reference files of a job: glossary, TM, style guide (#59).

    GET    /jobs/{id}/references                   files + this client's library
    POST   /jobs/{id}/references                   upload (kind = glossary|tm|style)
    PUT    /jobs/{id}/references/mapping           confirm a spreadsheet's columns
    DELETE /jobs/{id}/references?file=             remove (lead)
    GET    /jobs/{id}/references/download?file=    the file as uploaded
    POST   /jobs/{id}/references/save?file=        save for this client (lead)
    POST   /jobs/{id}/references/library           add a file from the library
    PUT    /jobs/{id}/references/tm                trust level, language, partner
    POST   /jobs/{id}/references/tm/script         let the AI read a TM file
    PUT    /jobs/{id}/references/tm/script/confirm a person confirms that reading
    PUT    /jobs/{id}/references/glossary          trust, ignore, language, partner
    POST   /jobs/{id}/references/glossary/script   let the AI read a glossary file
    PUT    /jobs/{id}/references/glossary/script/confirm

TM files are earlier translations (#142, tm_files.py): read like source
files, given a trust level (locked · reuse · post_edit · reference), and
applied before translation.

Who may do what: anyone signed in uploads, maps and downloads. Removing a
file and saving one for the whole client are lead actions under the same
`ORBIT8_PE_LEADS` rule as post-editing (unset = everyone is a lead).

Glossary files are refused once G1 is approved (the glossary is frozen;
changing a locked term is #74). Glossary and TM files cannot be removed
while the job is running: the pipeline may be reading them.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .. import references as rf
from .. import glossary_files
from .. import reference_reading
from .. import tm_files
from ..controller import Job
from . import action_http
from .pe_api import is_lead, leads


class ReferencesOut(BaseModel):
    files: List[Dict[str, Any]] = Field(default_factory=list)
    #: Files saved for this client, addable to any of its jobs.
    library: List[Dict[str, Any]] = Field(default_factory=list)
    #: True once G1 is approved: no glossary file can be added or removed.
    glossary_locked: bool = False
    source_lang: Optional[str] = None
    target_locales: List[str] = Field(default_factory=list)
    #: What the last change did (glossary locales updated, TM pairs loaded).
    applied: Dict[str, Any] = Field(default_factory=dict)
    #: Orbit8's built-in starter style guide for each target locale that
    #: has one: {locale, template_id, title, rules}. Downloadable from
    #: /templates/{template_id}/download; a starting point for the client's
    #: own guide.
    starter_style_guides: List[Dict[str, Any]] = Field(default_factory=list)


class RefMappingIn(BaseModel):
    file: str
    #: {sheet, header_row, source, targets: {locale: column}, type, note};
    #: null goes back to the proposal.
    mapping: Optional[Dict[str, Any]] = None


class TMSettingsIn(BaseModel):
    file: str
    #: locked · reuse · post_edit · reference; null = the recommendation
    trust: Optional[str] = None
    #: the language a single-language file is in
    lang: Optional[str] = None
    #: the source-language file a translated file pairs with
    partner: Optional[str] = None
    #: which of the fields above this request sets
    fields: List[str] = Field(default_factory=lambda: ["trust"])


class GlossarySettingsIn(BaseModel):
    file: str
    #: locked (default) · preferred · dnt · forbidden (#143)
    trust: Optional[str] = None
    #: true: its terms leave the glossary and G1 no longer waits for it
    ignored: Optional[bool] = None
    lang: Optional[str] = None
    partner: Optional[str] = None


class TMScriptIn(BaseModel):
    file: str
    instruction: Optional[str] = None
    #: what a person says is wrong with the last reading
    correction: Optional[str] = None


class LibraryIn(BaseModel):
    #: "<kind>/<file>" as listed in `library`.
    name: str


def register(app, get_job, require_user, run, save_upload) -> None:

    def tenant(job: Job) -> str:
        return job.control.get("tenant_id") or "default"

    def root(job: Job) -> Path:
        return job.store.root

    def running(job: Job) -> bool:
        return run.state(job.job_id).status == "running"

    def require_lead(user: Optional[str], what: str) -> None:
        if not is_lead(user):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                f"only a lead can {what} "
                                f"(leads: {', '.join(leads())})")

    def entry_of(refs: rf.References, name: str) -> dict:
        try:
            return refs.get(name)
        except KeyError:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                f"{name!r} is not a reference file of this "
                                f"job") from None

    def describe_all(job: Job, refs: rf.References) -> List[Dict[str, Any]]:
        entries = refs.entries()
        kinds = {e["kind"] for e in entries}
        read = {**(tm_files.describe(job) if "tm" in kinds else {}),
                **(glossary_files.describe(job) if "glossary" in kinds
                   else {})}
        out = []
        for e in entries:
            if e["kind"] == "style":
                out.append(refs.describe(e))
                continue
            path = refs.path_of(e)
            base = (refs.describe(e) if path.suffix.lower() in rf.TABULAR
                    else {**e, "size": path.stat().st_size if path.exists()
                          else 0, "format": path.suffix.lower().lstrip("."),
                          "source_lang": refs.source_lang})
            info = read.get(e["name"], {})
            out.append({**base, **info, "tm": info,
                        "pairs": [f"{refs.source_lang}→{loc}" for loc in
                                  info.get("counts", {})]})
        return out

    def overview(job: Job, applied: Optional[dict] = None) -> ReferencesOut:
        refs = job.references()
        return ReferencesOut(
            files=describe_all(job, refs),
            library=rf.library(root(job), tenant(job)),
            glossary_locked=job.approved("G1"),
            source_lang=refs.source_lang, target_locales=refs.locales,
            applied=applied or {},
            starter_style_guides=starters(refs.source_lang, refs.locales))

    def starters(source_lang: str, locales: List[str]) -> List[dict]:
        from ..style_defaults import default_guide
        from ..template_library import starter_style_guide
        out = []
        for locale in locales:
            template = starter_style_guide(source_lang, locale)
            if template is None:
                continue
            guide = default_guide(*template.pair)
            out.append({"locale": locale, "template_id": template.id,
                        "title": template.title,
                        "rules": len(guide.rules) if guide else 0})
        return out

    def take_effect(job: Job, kind: str, *, removed: Optional[str] = None
                    ) -> dict:
        """Apply a change now where it is safe to: TM pairs reload; the
        staged glossary is updated unless the job is running (ASSET, or at
        the latest G1, merges it then)."""
        if kind == "glossary":
            reference_reading.adopt_scripts(job, "glossary")
        if kind == "tm":
            adopted = tm_files.adopt_scripts(job)
            return {"tm_pairs": job.load_reference_tm(),
                    **({"tm_read_by_saved_script": adopted} if adopted else {})}
        if kind == "glossary" and not job.approved("G1"):
            if running(job):
                return {"glossary": "merged when the glossary is staged, "
                                    "at the latest before G1"}
            return {"glossary": job.apply_reference_glossaries(removed=removed)}
        return {}

    def refuse_locked_glossary(job: Job, kind: str) -> None:
        if kind == "glossary" and job.approved("G1"):
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "G1 is approved, so the glossary is locked; "
                                "a glossary file can no longer be added or "
                                "removed")

    @app.get("/jobs/{job_id}/references", response_model=ReferencesOut,
             dependencies=[Depends(require_user)])
    def list_references(job: Job = Depends(get_job)) -> ReferencesOut:
        """Each reference file with what was understood from it: status
        (ok · needs_mapping · empty · error · stored), counts per target
        locale, the language pairs, a sample, and for spreadsheets the
        proposed column mapping."""
        return overview(job)

    @app.post("/jobs/{job_id}/references", response_model=ReferencesOut,
              dependencies=[Depends(require_user)])
    async def add_references(files: List[UploadFile] = File(...),
                             kind: Optional[str] = Form(None),
                             job: Job = Depends(get_job),
                             user: Optional[str] = Depends(require_user)
                             ) -> ReferencesOut:
        """Upload reference files. `kind` is required for spreadsheets
        (they could be a glossary, a TM or a style guide); .tmx, .tbx,
        .docx, .pdf, .md and .txt say what they are."""
        refs = job.references()
        kinds = set()
        for upload in files:
            want = kind or rf.guess_kind(Path(upload.filename or "").suffix)
            if want is None:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"{upload.filename}: say whether this is a glossary, a "
                    f"TM or a style guide")
            try:
                folder = refs.folder(want)
            except rf.ReferenceError as err:
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                    str(err)) from None
            refuse_locked_glossary(job, want)
            # A suffix the kind cannot take is refused before the upload is
            # written (save_upload sanitises the name and never overwrites).
            suffix = Path(upload.filename or "").suffix.lower()
            if suffix not in rf.SUFFIXES[want]:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"{upload.filename}: a {want} must be one of "
                    f"{', '.join(sorted(rf.SUFFIXES[want]))}")
            dest = await save_upload(upload, folder)
            try:
                refs.check(dest, want)
            except rf.ReferenceError as err:
                dest.unlink(missing_ok=True)
                status_code = (status.HTTP_413_CONTENT_TOO_LARGE
                               if "larger than" in str(err)
                               else status.HTTP_400_BAD_REQUEST)
                raise HTTPException(status_code, str(err)) from None
            for path in (unzip(dest, folder) if dest.suffix.lower() == ".zip"
                         else [dest]):
                refs.add(path, want, by=user)
            kinds.add(want)
        applied: Dict[str, Any] = {}
        for each in sorted(kinds):
            applied.update(take_effect(job, each))
        return overview(job, applied)

    def unzip(archive: Path, folder: Path) -> List[Path]:
        """The files of a TM .zip, side by side in the TM folder (the
        source intake's checks: no unsafe paths, links or junk)."""
        from .sources_api import expand_zip
        kept, _skipped = expand_zip(archive, folder)
        out = []
        for path in kept:
            dest, n = folder / path.name, 2
            while dest.exists():
                dest = folder / f"{path.stem}-{n}{path.suffix}"
                n += 1
            path.replace(dest)
            out.append(dest)
        import shutil
        shutil.rmtree(folder / archive.stem, ignore_errors=True)
        if not out:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"{archive.name} holds no file a translation "
                                f"memory can be read from")
        return out

    @app.put("/jobs/{job_id}/references/tm", response_model=ReferencesOut,
             dependencies=[Depends(require_user)])
    def tm_settings(body: TMSettingsIn, job: Job = Depends(get_job),
                    user: Optional[str] = Depends(require_user)
                    ) -> ReferencesOut:
        """A TM file's trust level (only a lead locks), the language of a
        single-language file, or the source file it pairs with."""
        args = {"file": body.file}
        for name in body.fields:
            if name in ("trust", "lang", "partner"):
                args[name] = getattr(body, name)
        action_http.call(app, run, "set_tm_file", job, args, user)
        return overview(job, take_effect(job, "tm"))

    @app.post("/jobs/{job_id}/references/tm/script",
              dependencies=[Depends(require_user)])
    def tm_script(body: TMScriptIn, job: Job = Depends(get_job),
                  user: Optional[str] = Depends(require_user)) -> dict:
        """Let the AI read a TM file no built-in reader can (in the
        background; the file then waits for a person to confirm)."""
        return action_http.call(app, run, "read_reference_file", job,
                                {**body.model_dump(exclude_none=True),
                                 "file": f"tm/{body.file}"}, user)

    @app.put("/jobs/{job_id}/references/tm/script/confirm",
             response_model=ReferencesOut,
             dependencies=[Depends(require_user)])
    def tm_script_confirm(file: str, job: Job = Depends(get_job),
                          user: Optional[str] = Depends(require_user)
                          ) -> ReferencesOut:
        action_http.call(app, run, "confirm_reference_script", job,
                         {"file": f"tm/{file}"}, user)
        return overview(job, take_effect(job, "tm"))

    @app.put("/jobs/{job_id}/references/glossary",
             response_model=ReferencesOut,
             dependencies=[Depends(require_user)])
    def glossary_settings(body: GlossarySettingsIn,
                          job: Job = Depends(get_job),
                          user: Optional[str] = Depends(require_user)
                          ) -> ReferencesOut:
        """A glossary file's trust (locked · preferred), ignoring it (G1
        then goes ahead without it), or a single-language file's language
        and partner."""
        args: Dict[str, Any] = {"file": f"glossary/{body.file}"}
        for name in ("trust", "ignored", "lang", "partner"):
            if getattr(body, name) is not None:
                args[name] = getattr(body, name)
        action_http.call(app, run, "set_glossary_file", job, args, user)
        return overview(job, take_effect(job, "glossary",
                                         removed=body.file))

    @app.post("/jobs/{job_id}/references/glossary/script",
              dependencies=[Depends(require_user)])
    def glossary_script(body: TMScriptIn, job: Job = Depends(get_job),
                        user: Optional[str] = Depends(require_user)) -> dict:
        """Let the AI read a glossary file no built-in reader can (in the
        background; the file then waits for a person to confirm)."""
        return action_http.call(app, run, "read_reference_file", job,
                                {**body.model_dump(exclude_none=True),
                                 "file": f"glossary/{body.file}"}, user)

    @app.put("/jobs/{job_id}/references/glossary/script/confirm",
             response_model=ReferencesOut,
             dependencies=[Depends(require_user)])
    def glossary_script_confirm(file: str, job: Job = Depends(get_job),
                                user: Optional[str] = Depends(require_user)
                                ) -> ReferencesOut:
        action_http.call(app, run, "confirm_reference_script", job,
                         {"file": f"glossary/{file}"}, user)
        return overview(job, take_effect(job, "glossary"))

    @app.put("/jobs/{job_id}/references/mapping",
             response_model=ReferencesOut,
             dependencies=[Depends(require_user)])
    def save_reference_mapping(body: RefMappingIn,
                               job: Job = Depends(get_job)) -> ReferencesOut:
        """Confirm (or clear) which columns of a glossary/TM spreadsheet are
        the source and each target language."""
        refs = job.references()
        entry = entry_of(refs, body.file)
        refuse_locked_glossary(job, entry["kind"])
        try:
            refs.set_mapping(body.file, body.mapping)
        except rf.ReferenceError as err:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(err)) from None
        # A changed mapping replaces what this file contributed.
        if entry["kind"] == "glossary" and entry.get("applied"):
            refs._update(body.file, applied=[])
            applied = take_effect(job, "glossary", removed=entry["file"])
        else:
            applied = take_effect(job, entry["kind"])
        return overview(job, applied)

    @app.delete("/jobs/{job_id}/references", response_model=ReferencesOut,
                dependencies=[Depends(require_user)])
    def remove_reference(file: str, job: Job = Depends(get_job),
                         user: Optional[str] = Depends(require_user)
                         ) -> ReferencesOut:
        """Remove a reference file (lead). Its glossary terms leave the
        staged glossary; its TM pairs leave the TM."""
        require_lead(user, "remove a reference file")
        refs = job.references()
        entry = entry_of(refs, file)
        refuse_locked_glossary(job, entry["kind"])
        if entry["kind"] in ("glossary", "tm") and running(job):
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "the job is running; wait for it to stop")
        refs.remove(file)
        return overview(job, take_effect(job, entry["kind"],
                                         removed=entry["file"]))

    @app.get("/jobs/{job_id}/references/download",
             dependencies=[Depends(require_user)])
    def download_reference(file: str, job: Job = Depends(get_job)
                           ) -> FileResponse:
        refs = job.references()
        path = refs.path_of(entry_of(refs, file))
        if not path.exists():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "file is gone")
        return FileResponse(path, filename=path.name)

    @app.post("/jobs/{job_id}/references/save", response_model=ReferencesOut,
              dependencies=[Depends(require_user)])
    def save_for_client(file: str, job: Job = Depends(get_job),
                        user: Optional[str] = Depends(require_user)
                        ) -> ReferencesOut:
        """Copy a file (and its confirmed mapping) into this client's
        library, so later jobs can add it in one click (lead)."""
        require_lead(user, "save a reference file for the client")
        refs = job.references()
        entry_of(refs, file)
        rf.save_to_library(refs, file, root(job), tenant(job))
        return overview(job)

    @app.post("/jobs/{job_id}/references/library",
              response_model=ReferencesOut,
              dependencies=[Depends(require_user)])
    def add_from_library(body: LibraryIn, job: Job = Depends(get_job),
                         user: Optional[str] = Depends(require_user)
                         ) -> ReferencesOut:
        """Add a file saved for this client to this job."""
        kind = body.name.partition("/")[0]
        refuse_locked_glossary(job, kind)
        refs = job.references()
        try:
            rf.copy_from_library(refs, body.name, root(job), tenant(job),
                                 by=user)
        except rf.ReferenceError as err:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(err)) from None
        return overview(job, take_effect(job, kind))

