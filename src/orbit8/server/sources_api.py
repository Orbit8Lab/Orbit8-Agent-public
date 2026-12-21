"""Source files of a job, before ingest (multi-file, .zip, column mapping).

A job may hold several source files; a .zip is unpacked on arrival. Until
INGEST has run, files can be added or removed and a spreadsheet's columns
mapped (key / source / context / max length). `GET /jobs/{id}/sources`
shows what each file yields, so a person confirms the extraction before
any model time is spent.
"""
from __future__ import annotations

import shutil
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional

from fastapi import Depends, File, HTTPException, UploadFile, status
from pydantic import BaseModel, Field

from .. import source_formats as sf
from ..controller import Job

#: A .zip is refused past these: the count stops a folder of thousands of
#: images, the size a decompression bomb.
MAX_ZIP_FILES = 500
MAX_ZIP_BYTES = 500 * 1024 * 1024
_JUNK = ("__MACOSX/", ".DS_Store", "Thumbs.db", "desktop.ini")


class ScriptIn(BaseModel):
    #: The file as listed by GET /jobs/{id}/sources.
    file: str
    #: What is wrong with what the current script reads (revise it).
    correction: Optional[str] = None
    instruction: Optional[str] = None


class ExistingIn(BaseModel):
    use: str
    locale: Optional[str] = None


class MappingIn(BaseModel):
    #: The file as listed by GET /jobs/{id}/sources (relative name).
    file: str
    #: {sheet, header_row (0 = none), key, source, context[], max_len};
    #: null clears a saved mapping (back to the proposal).
    mapping: Optional[Dict[str, Any]] = None


class LanguagesIn(BaseModel):
    source_lang: Optional[str] = None
    target_locales: Optional[List[str]] = None


class SourcesOut(BaseModel):
    files: List[Dict[str, Any]] = Field(default_factory=list)
    key_clashes: List[str] = Field(default_factory=list)
    total: int = 0
    ready: bool = False
    blocking: List[str] = Field(default_factory=list)
    #: Files a .zip held that are not source formats (images, docs…).
    skipped: List[str] = Field(default_factory=list)
    #: True once INGEST has run: the sources are fixed from then on.
    ingested: bool = False
    #: What to do with translations the files already hold (#64):
    #: {use: review|ignore, locale, by}; None until someone chooses.
    existing_translations: Optional[Dict[str, Any]] = None


def expand_zip(archive: Path, folder: Path) -> tuple[List[Path], List[str]]:
    """Unpack the source files of a .zip into `folder/<zip name>/`.
    Paths that escape the folder, links and junk are refused or skipped;
    files of unknown types are reported, not extracted."""
    target = folder / archive.stem
    kept: List[Path] = []
    skipped: List[str] = []
    try:
        zf = zipfile.ZipFile(archive)
    except zipfile.BadZipFile:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"{archive.name} is not a valid .zip") from None
    with zf:
        members = [m for m in zf.infolist() if not m.is_dir()]
        if len(members) > MAX_ZIP_FILES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"{archive.name} holds {len(members)} files; "
                                f"the limit is {MAX_ZIP_FILES}")
        if sum(m.file_size for m in members) > MAX_ZIP_BYTES:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE,
                                f"{archive.name} unpacks to more than "
                                f"{MAX_ZIP_BYTES // (1024 * 1024)} MB")
        for m in members:
            name = m.filename
            parts = PurePosixPath(name).parts
            if (name.startswith("/") or ".." in parts or not parts
                    or (m.external_attr >> 16) & 0o170000 == 0o120000):
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                    f"{archive.name} contains an unsafe path "
                                    f"{name!r}")
            if any(j in name for j in _JUNK) or parts[-1].startswith("."):
                continue
            if PurePosixPath(name).suffix.lower() not in sf.SUPPORTED:
                skipped.append(name)
                continue
            dest = target.joinpath(*parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(m) as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out)
            kept.append(dest)
    archive.unlink(missing_ok=True)
    return kept, skipped


async def receive(uploads: List[UploadFile], received: Path, save_upload
                  ) -> tuple[List[Path], List[str]]:
    """Save every upload; unpack .zip files. (paths, skipped zip members)"""
    paths: List[Path] = []
    skipped: List[str] = []
    for upload in uploads:
        dest = await save_upload(upload, received)
        if dest.suffix.lower() == ".zip":
            kept, skip = expand_zip(dest, received)
            if not kept:
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                    f"{dest.name} has no source files "
                                    f"({', '.join(sorted(sf.SUPPORTED))})")
            paths += kept
            skipped += skip
        else:
            paths.append(dest)
    return paths, skipped


def register(app, get_job, require_user, run, save_upload) -> None:

    def received_dir(job: Job) -> Path:
        return job.store.job_dir / "10-received"

    def name_of(job: Job, path: str) -> str:
        try:
            return Path(path).relative_to(received_dir(job)).as_posix()
        except ValueError:
            return Path(path).name

    def by_name(job: Job, name: str) -> str:
        for path in job.control.get("source_files", []):
            if name_of(job, path) == name:
                return path
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            f"{name!r} is not a source file of this job")

    def require_editable(job: Job) -> None:
        if run.state(job.job_id).status == "running":
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "the job is running; wait for it to stop")
        if job.store.exists(1, "strings"):
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "the sources were already ingested; later "
                                "changes go through an incremental drop")

    def source_lang(job: Job) -> Optional[str]:
        from ..schemas import IntakeBrief
        try:
            return job.store.read(0, "intake", IntakeBrief).source_lang
        except Exception:                                # noqa: BLE001
            return None

    def overview(job: Job, skipped: Optional[List[str]] = None) -> SourcesOut:
        control = job.control
        paths = [Path(p) for p in control.get("source_files", [])]
        data = sf.inspect_many(
            paths, names={str(p): name_of(job, str(p)) for p in paths},
            mappings=control.get("source_mappings") or {},
            source_lang=source_lang(job))
        from .. import existing_translations as et
        from .. import intake_review
        data = intake_review.apply(job, data, paths)
        for report, path in zip(data["files"], paths):
            report["existing"] = et.detect(path)
        return SourcesOut(**data, skipped=skipped or control.get(
            "source_skipped", []), ingested=job.store.exists(1, "strings"),
            existing_translations=et.choice(job))

    @app.get("/jobs/{job_id}/sources", response_model=SourcesOut,
             dependencies=[Depends(require_user)])
    def list_sources(job: Job = Depends(get_job)) -> SourcesOut:
        """Each source file: format, status (ok · needs_mapping · error ·
        empty · unsupported), how many strings it yields, a sample, and —
        for spreadsheets — sheets, headers, preview rows and the proposed
        column mapping."""
        return overview(job)

    @app.put("/jobs/{job_id}/languages", dependencies=[Depends(require_user)])
    def set_languages(body: LanguagesIn, job: Job = Depends(get_job),
                      user: Optional[str] = Depends(require_user)) -> dict:
        """Change the job's languages (standard codes) before work depends
        on them: the source until ingest, targets until the glossary step."""
        from . import action_http
        return action_http.call(app, run, "set_languages", job,
                                body.model_dump(exclude_none=True), user)

    @app.put("/jobs/{job_id}/sources/mapping", response_model=SourcesOut,
             dependencies=[Depends(require_user)])
    def save_mapping(body: MappingIn, job: Job = Depends(get_job)
                     ) -> SourcesOut:
        """Save (or clear) the column mapping of one spreadsheet."""
        require_editable(job)
        path = by_name(job, body.file)
        if Path(path).suffix.lower() not in sf.TABULAR:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "only spreadsheets (.xlsx, .xls, .csv, .tsv) "
                                "take a column mapping")
        control = job.control
        mappings = dict(control.get("source_mappings") or {})
        if body.mapping is None:
            mappings.pop(path, None)
        else:
            mappings[path] = sf.Mapping.from_dict(body.mapping).to_dict()
        control["source_mappings"] = mappings
        job.store.save_control(control)
        return overview(job)

    @app.post("/jobs/{job_id}/sources", response_model=SourcesOut,
              dependencies=[Depends(require_user)])
    async def add_sources(files: List[UploadFile] = File(...),
                          job: Job = Depends(get_job)) -> SourcesOut:
        """Add source files (or a .zip) before ingest."""
        require_editable(job)
        paths, skipped = await receive(files, received_dir(job), save_upload)
        control = job.control
        current = list(control.get("source_files", []))
        for p in paths:
            if str(p) not in current:
                current.append(str(p))
        control["source_files"] = current
        control["source_skipped"] = sorted(set(
            control.get("source_skipped", [])) | set(skipped))
        job.store.save_control(control)
        return overview(job, skipped)

    @app.delete("/jobs/{job_id}/sources", response_model=SourcesOut,
                dependencies=[Depends(require_user)])
    def remove_source(file: str, job: Job = Depends(get_job)) -> SourcesOut:
        """Remove one source file before ingest (at least one stays)."""
        require_editable(job)
        path = by_name(job, file)
        control = job.control
        current = [p for p in control.get("source_files", []) if p != path]
        if not current:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "a job needs at least one source file")
        control["source_files"] = current
        (control.get("source_mappings") or {}).pop(path, None)
        job.store.save_control(control)
        Path(path).unlink(missing_ok=True)
        return overview(job)

    @app.post("/jobs/{job_id}/sources/script", response_model=SourcesOut,
              dependencies=[Depends(require_user)])
    def write_script(body: ScriptIn, job: Job = Depends(get_job),
                     user: Optional[str] = Depends(require_user)) -> SourcesOut:
        """Let the AI write the script that reads a file with no built-in
        reader, or revise it from `correction` (#64). Runs in the
        background; the result waits on this page for a person."""
        from . import action_http
        action_http.call(app, run, "write_intake_script", job,
                         body.model_dump(exclude_none=True), user)
        return overview(job)

    @app.put("/jobs/{job_id}/sources/script/confirm",
             response_model=SourcesOut, dependencies=[Depends(require_user)])
    def confirm_script(body: ScriptIn, job: Job = Depends(get_job),
                       user: Optional[str] = Depends(require_user)
                       ) -> SourcesOut:
        """What the script reads is right: ingest may use it, and it is
        saved to the client's layout library (#64)."""
        from . import action_http
        action_http.call(app, run, "confirm_intake_script", job,
                         {"file": body.file}, user)
        return overview(job)

    @app.put("/jobs/{job_id}/sources/existing", response_model=SourcesOut,
             dependencies=[Depends(require_user)])
    def use_existing(body: ExistingIn, job: Job = Depends(get_job),
                     user: Optional[str] = Depends(require_user)) -> SourcesOut:
        """Review the translations the files already hold, or ignore them
        (#64). Changeable until translation into that language starts."""
        from . import action_http
        action_http.call(app, run, "use_existing_translations", job,
                         body.model_dump(exclude_none=True), user)
        return overview(job)
