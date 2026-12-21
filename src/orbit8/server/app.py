"""FastAPI application: jobs in, artifacts out.

Design notes that are load-bearing, not decoration:

* **No job table.** Status comes from `Job.derive()`, which reads the
  artifact tree. A database row would be a second source of truth that
  can drift from the artifacts; the whole controller design exists to
  avoid exactly that (design §3.2).
* **Uploads land here, not on the web front end.** Vercel caps request
  bodies at 4.5MB and real game exports exceed it, so the browser must
  POST the file to this service directly.
* **The server decides the organization (#154).** A job's `tenant_id`
  is the signed-in user's, never a request field; each organization's
  jobs live in their own root (`tenant_roots.py`); and every route with a
  job, session, segment or assignment in its path answers 404 for another
  organization's (`tenant_guard`), so ids cannot be probed.
"""
from __future__ import annotations

import mimetypes
import logging
import os
import shutil
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import (Body, Depends, FastAPI, File, Form, HTTPException,
                     Query, Request, UploadFile, status)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .. import glossary_table
from .. import outputs as job_outputs
from ..controller import Job
from ..pe.store import PEStore, default_db_path as default_pe_db
from ..safe_names import is_locale, safe_filename_part
from ..schemas import IntakeBrief
from ..tenancy import mark_private, mixed_tenant_warning
from . import account_api
from .accounts import (DEFAULT_TENANT, AccountStore, Principal,
                       default_db_path as default_accounts_db)
from .auth import Authenticator, names_from_env, users_from_env
from .tenant_roots import TenantRoots
from .chat import register as register_chat
from . import gaps_api
from . import lqa_api
from . import source_analysis_api
from . import drops_api, sources_api
from . import references_api
from . import templates_api
from . import lqa_rules_api
from . import glossary_history_api, source_issues_api, translations_api
from . import pilot_api
from . import timeline_api
from . import undo_api
from . import unmet_api
from . import limits
from . import trash_api
from .. import trash
from .pe_api import register as register_pe
from .progress import locale_progress
from .runner import JobRunner

# Uploads are capped here rather than at the proxy: the limit is a
# product decision (how big a job may be), not a deployment detail.
MAX_UPLOAD_BYTES = int(os.environ.get("ORBIT8_MAX_UPLOAD_BYTES",
                                      100 * 1024 * 1024))


# ------------------------------------------------------------ wire types

class StageOut(BaseModel):
    """`Stage` as JSON. `gate` set means a human must act before the job
    can advance — the UI renders that differently from work in progress."""
    phase: str
    action: str
    gate: Optional[str] = None
    target: Optional[str] = None
    detail: Optional[str] = None


class JobSummary(BaseModel):
    job_id: str
    tenant_id: str
    #: The organization's display name (the operator sees several).
    tenant_name: Optional[str] = None
    created_at: Optional[str] = None
    game: Optional[str] = None
    stage: StageOut
    run_state: str = "idle"
    run_error: Optional[str] = None


class LocaleProgress(BaseModel):
    """String counts for one locale, from its run database. `done` counts
    strings needing no more machine work; `by_status` has the full split
    (pending, accepted, mtpe, flagged, …)."""
    locale: str
    total: int
    done: int
    by_status: Dict[str, int] = Field(default_factory=dict)


class RunInfo(BaseModel):
    """Timing of the background run, set while a run is or was active
    since the agent last started."""
    started_at: Optional[str] = None
    step_started_at: Optional[str] = None
    steps_done: int = 0


class JobDetail(JobSummary):
    source_lang: Optional[str] = None
    target_locales: List[str] = Field(default_factory=list)
    approvals: dict = Field(default_factory=dict)
    #: Undone approvals, oldest first: {gate, by, at, reason, ...} (#39).
    revocations: List[dict] = Field(default_factory=list)
    progress: Optional[dict] = None
    run: Optional[RunInfo] = None
    locales: List[LocaleProgress] = Field(default_factory=list)
    #: The pending gate's warnings (LQA coverage, unclassified strings)
    #: and blockers (unsubmitted post-editing): #81.
    gate_warnings: List[str] = Field(default_factory=list)
    gate_blockers: List[str] = Field(default_factory=list)
    #: Codes standardized at creation ("'cn' ... standardized to 'zh-CN'").
    language_notes: List[str] = Field(default_factory=list)
    #: #125: the version of the sources the job is working on (2, 3…) and
    #: how many of its strings are new, changed or back; None on the first.
    source_version: Optional[int] = None
    version_strings: Optional[int] = None


class ApproveIn(BaseModel):
    gate: str
    by: str
    note: Optional[str] = None


class ArtifactRef(BaseModel):
    stage: int
    name: str
    attempts: List[int]


class JobFile(BaseModel):
    """Any file a job holds or produced, whatever its format.

    `path` is relative to the project folder and is the id
    `GET /jobs/{id}/files/download?path=` takes. `kind` groups files for
    people: glossary · lqa_report · delivery · translation · source ·
    export · stage."""
    path: str
    filename: str
    ext: str
    kind: str
    stage: Optional[int] = None
    attempt: Optional[int] = None
    locale: Optional[str] = None
    size: int
    modified_at: str
    tool: Optional[str] = None


# Types Python's mimetypes table misses or gets wrong for this domain.
_MEDIA_TYPES = {
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".md": "text/markdown; charset=utf-8",
    ".po": "text/x-gettext-translation; charset=utf-8",
    ".tbx": "application/x-tbx+xml",
    ".csv": "text/csv; charset=utf-8",
    ".tsv": "text/tab-separated-values; charset=utf-8",
    ".xlsx": ("application/vnd.openxmlformats-officedocument."
              "spreadsheetml.sheet"),
}


def _media_type(path: Path) -> str:
    return (_MEDIA_TYPES.get(path.suffix.lower())
            or mimetypes.guess_type(path.name)[0]
            or "application/octet-stream")


# ------------------------------------------------------------------ app

def configure_logging() -> None:
    """Send the agent's own INFO logs to stderr, where `fly logs` reads.

    Nothing configured logging before #89, so Python's default level
    (WARNING) dropped every `orbit8.*` INFO line in production: only
    uvicorn's request lines and errors reached the log. Level from
    ORBIT8_LOG_LEVEL (default INFO). Idempotent."""
    logger = logging.getLogger("orbit8")
    if not any(getattr(h, "_orbit8", False) for h in logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(
            "%(levelname)s %(name)s: %(message)s"))
        handler._orbit8 = True                  # type: ignore[attr-defined]
        logger.addHandler(handler)
    logger.setLevel(os.environ.get("ORBIT8_LOG_LEVEL", "INFO").upper())


def create_app(jobs_root: Optional[Path] = None,
               runner: Optional[JobRunner] = None) -> FastAPI:
    """Build the app. Both dependencies are injectable so tests can run
    against a tmp_path root and a synchronous runner."""
    configure_logging()
    root = Path(jobs_root or os.environ.get("ORBIT8_JOBS_ROOT", "./jobs"))
    root.mkdir(parents=True, exist_ok=True)
    run = runner or JobRunner(root)
    # One jobs root per organization; `root` is the default one's (#154).
    roots = TenantRoots(root)
    if run.locate is None:
        run.locate = roots.locate

    # Accounts (#155). The ORBIT8_BASIC_AUTH users are seeded into the
    # `default` organization so the existing team signs in as before.
    accounts = AccountStore(default_accounts_db(root))
    accounts.seed_from_env(users_from_env(),
                           leads=names_from_env("ORBIT8_PE_LEADS"),
                           admins=names_from_env("ORBIT8_ADMINS"))
    # The service's own databases sit inside the default organization's
    # project folder (/data); the agent's file tools must not read them.
    _mark_service_folder(accounts.path.parent, root)

    # Fail closed: a deployment without accounts would be a public API
    # that creates jobs and spends model tokens. Forgetting to set a
    # secret is the likeliest way to publish one by accident, so it stops
    # the boot instead of passing quietly.
    if not accounts.has_users() and os.environ.get("ORBIT8_ENV") == "production":
        raise RuntimeError(
            "no user accounts: ORBIT8_BASIC_AUTH is required when "
            "ORBIT8_ENV=production (or create one with "
            "`python -m orbit8.server.accounts_cli add-user`); set it with: "
            "fly secrets set ORBIT8_BASIC_AUTH='user:password'")
    auth = Authenticator(accounts if accounts.has_users() else None)
    from .pe_api import set_role_lookup
    set_role_lookup(accounts.role_of if auth.enabled else None)

    def require_principal(request: Request) -> Principal:
        return auth.principal(request)

    def require_user(
            principal: Principal = Depends(require_principal)) -> Optional[str]:
        """The caller's username (None only when auth is off)."""
        return principal.username

    def tenant_root(
            principal: Principal = Depends(require_principal)) -> Path:
        """The caller's organization's jobs root."""
        return roots.root_for(principal.tenant_id)

    def managed_roots(
            principal: Principal = Depends(require_principal)) -> List[Path]:
        """The jobs roots whose trash and requests the caller oversees:
        every organization's for the operator, else their own."""
        if principal.is_operator:
            return list(roots.roots().values())
        return [roots.root_for(principal.tenant_id)]

    def load_job(job_id: str, tenant_id: str) -> Job:
        """Load a job of `tenant_id`, or 404 — the same 404 whether the
        job does not exist or belongs to another organization. Rejects
        path separators: `job_id` becomes a directory name."""
        if not job_id or "/" in job_id or "\\" in job_id or job_id == "..":
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "invalid job id")
        job = Job(roots.root_for(tenant_id, create=False), job_id)
        if (not job.store.job_json.exists()
                or (job.control.get("tenant_id") or DEFAULT_TENANT)
                != tenant_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                f"no such job: {job_id}")
        return job

    def find_job(job_id: str, principal: Principal) -> Job:
        """A job the caller may see, or 404 (the same 404 as a job that
        does not exist). The operator sees every organization's; a client
        only its own; a contractor none (their work is post-editing)."""
        if principal.is_contractor:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                f"no such job: {job_id}")
        if principal.is_operator:
            if not job_id or "/" in job_id or "\\" in job_id or job_id == "..":
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                    "invalid job id")
            owner = roots.owner(job_id)
            if owner is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND,
                                    f"no such job: {job_id}")
            return load_job(job_id, owner)
        return load_job(job_id, principal.tenant_id)

    def contractor_may(principal: Principal, request: Request) -> None:
        """A contractor reaches only their own post-editing work: an
        allow-list of routes, and within them only the sessions, segments
        and assignments they edit or review. Anything else is 404 (an id
        they may not see) or 403 (a route they may not use)."""
        route = request.scope.get("route")
        template = getattr(route, "path", request.url.path)
        if (request.method, template) not in CONTRACTOR_ROUTES:
            if OWNED_PATH_PARAMS & request.path_params.keys():
                key = next(k for k in ("job_id", "session_id", "segment_id",
                                       "assignment_id")
                           if k in request.path_params)
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND,
                    _NOT_FOUND[key].format(request.path_params[key]))
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                "contractor accounts can open only the "
                                "post-editing work assigned to them")
        params = request.path_params
        if not OWNED_PATH_PARAMS & params.keys():
            return
        work = pe_store.work_of(principal.username)
        mine = {a["id"] for a in work}
        sessions = {a["session_id"] for a in work}
        if "session_id" in params:
            ok = params["session_id"] in sessions
            key = "session_id"
        elif "segment_id" in params:
            ok = pe_store.segment_assignment(params["segment_id"]) in mine
            key = "segment_id"
        else:
            key = "assignment_id"
            try:
                ok = int(params["assignment_id"]) in mine
            except ValueError:
                ok = False
        if not ok:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                _NOT_FOUND[key].format(params[key]))

    def tenant_guard(request: Request) -> None:
        """Every route, before anything else: an id in the path must belong
        to an organization the caller may see, and a contractor may use
        only their allow-list. Global, so a route added later cannot
        forget it (tests/test_tenant_isolation.py enumerates them)."""
        params = request.path_params
        state = getattr(request.state, "orbit8_principal", None)
        principal = state
        if principal is None and (OWNED_PATH_PARAMS & params.keys()
                                  or request.url.path not in UNGUARDED):
            principal = auth.principal(request)
        if principal is None:
            return
        if principal.is_contractor:
            contractor_may(principal, request)
            return
        if "job_id" in params:
            find_job(params["job_id"], principal)
        for key in ("session_id", "segment_id", "assignment_id"):
            if key in params:
                owner = pe_store.tenant_of(key, params[key])
                if owner is not None and not principal.can_see(owner):
                    raise HTTPException(status.HTTP_404_NOT_FOUND,
                                        _NOT_FOUND[key].format(params[key]))
    weak = limits.weak_passwords(users_from_env())
    if weak:
        logging.getLogger("orbit8.server").warning(
            "short passwords (under 12 characters) for: %s; set longer ones "
            "with fly secrets set ORBIT8_BASIC_AUTH=...", ", ".join(weak))

    # Interactive docs are handy in beta and are an information leak once
    # there are real customers; off by default in production.
    docs_on = os.environ.get("ORBIT8_ENV") != "production" or (
        os.environ.get("ORBIT8_ENABLE_DOCS") == "1")
    app = FastAPI(title="Orbit8 Agent", version="0.1.0",
                  docs_url="/docs" if docs_on else None,
                  redoc_url="/redoc" if docs_on else None,
                  openapi_url="/openapi.json" if docs_on else None,
                  dependencies=[Depends(tenant_guard)])

    # Vercel and this service are different origins, so the browser
    # needs CORS from the start. Origins come from the environment
    # because the preview URL differs per deployment.
    # Rate, sign-in throttling and body limits run before any route. Added
    # before CORS so CORS stays outermost: a 401/413/429 must still carry
    # the CORS headers or the browser reports a network error instead.
    app.add_middleware(limits.Gatekeeper, auth=auth)

    origins = [o for o in os.environ.get("ORBIT8_CORS_ORIGINS", "").split(",")
               if o]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins or ["http://localhost:3000"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"])

    app.state.jobs_root = root
    app.state.tenant_roots = roots
    app.state.runner = run
    app.state.accounts = accounts
    app.state.auth = auth
    app.state.load_job = load_job
    app.state.find_job = find_job

    def get_job(job_id: str,
                principal: Principal = Depends(require_principal)) -> Job:
        """A job the caller may see (their organization's, or any for the
        operator), or 404."""
        return find_job(job_id, principal)

    def org_name(tenant_id: str) -> str:
        tenant = accounts.tenant(tenant_id)
        return tenant["name"] if tenant else tenant_id
    # Every rendering of a job names its organization (`_summary`).
    run.org_name = org_name

    def filing_org(principal: Principal, requested: Optional[str]) -> str:
        """The organization a new or moved job is filed under. Only the
        operator chooses (a client's `tenant_id` is ignored, #154), and
        only an operator or client organization can own a project."""
        if not principal.is_operator or not (requested or "").strip():
            return principal.tenant_id
        tenant = accounts.tenant(requested.strip())
        if tenant is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"no organization {requested!r}")
        if tenant["kind"] == "contractor":
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"{tenant['name']} is a contractor: a project belongs to a "
                f"client (assign contractors its post-editing instead)")
        return tenant["id"]

    account_api.register(app, auth, require_principal)

    # ------------------------------------------------------------ health

    @app.get("/health")
    def health() -> dict:
        """Unauthenticated on purpose: the platform health check runs
        before any secret is available, and this leaks nothing."""
        skills = getattr(app.state, "chat_skills", None)
        # How many stage playbooks the chat agent has: 0 on a deployed
        # image means docs/skills/ did not ship (#55).
        return {"ok": True, "jobs_root": str(root),
                "playbooks": len(skills.skills) if skills else 0}

    # -------------------------------------------------------------- jobs

    @app.post("/jobs", response_model=JobDetail,
              status_code=status.HTTP_201_CREATED,
              dependencies=[Depends(require_user)])
    async def create_job(
            file: Optional[UploadFile] = File(None),
            files: Optional[List[UploadFile]] = File(None),
            game: str = Form(...),
            source_lang: str = Form(...),
            target_locales: str = Form(...),
            engine: str = Form("unknown"),
            genre: str = Form(""),
            job_id: Optional[str] = Form(None),
            autostart: bool = Form(True),
            # #66: stop after source analysis for a person to check it
            source_review: bool = Form(True),
            # The client organization: honoured for the operator only.
            tenant_id: Optional[str] = Form(None),
            principal: Principal = Depends(require_principal)) -> JobDetail:
        """Accept the source file(s) and open a job.

        `file` and/or `files` — several source files, any supported format
        (source_formats.SUPPORTED); a .zip is unpacked. Returns as soon as
        the intake artifact is written. The agent runs in the background,
        so a two-hour job does not hold the request open — unless a
        spreadsheet needs its columns confirmed (GET /jobs/{id}/sources),
        in which case the job waits for POST /jobs/{id}/run.
        """
        uploads = [u for u in ([file] if file else []) + list(files or [])
                   if u is not None and (u.filename or "")]
        if not uploads:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "upload at least one source file")
        # The organization is the caller's — or, for the operator, the
        # client it chose. Anyone else's `tenant_id` is ignored (#154).
        tenant_id = filing_org(principal, tenant_id)
        troot = roots.root_for(tenant_id)
        jid = job_id or f"job-{datetime.now(timezone.utc):%Y%m%d}-{uuid.uuid4().hex[:8]}"
        if not jid or "/" in jid or "\\" in jid or jid in (".", ".."):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid job id")
        # Unique across organizations: the runner finds a job by id alone.
        if roots.locate(jid) is not None or (troot / jid).exists():
            raise HTTPException(status.HTTP_409_CONFLICT,
                                f"job {jid} already exists")

        locales = [x.strip() for x in target_locales.split(",") if x.strip()]
        if not locales:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "target_locales must name at least one locale")
        # Locales become filenames (glossary.v1.<locale>.json, runs/<locale>.db)
        # for the life of the job; reject a malformed one up front rather
        # than crash at the glossary stage hours later.
        bad = [x for x in [source_lang, *locales] if not is_locale(x)]
        if bad:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"not a locale code: {', '.join(bad)} "
                f"(use codes like en, zh, zh-CN, pt-BR)")
        # "cn" has a locale's shape but is a country: the job would run
        # with no language rules (style guide, CJK checks) matching it.
        # Standardized here and noted on the job.
        from ..job_languages import standardize_all
        source_lang, locales, language_notes = standardize_all(
            source_lang, locales)
        if source_lang in locales:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"{source_lang!r} is both the source and a "
                                f"target language")

        # Stream to disk under the job's own directory, and enforce the
        # size cap while writing: reading first and checking after is how
        # a large upload becomes an OOM.
        received = troot / jid / "10-received"
        try:
            dests, skipped = await sources_api.receive(uploads, received,
                                                       _save_upload)
        except HTTPException:
            shutil.rmtree(troot / jid, ignore_errors=True)
            raise

        intake = IntakeBrief(
            game=game, source_lang=source_lang, target_locales=locales,
            engine=engine, tenant_id=tenant_id,
            genre=[g.strip() for g in genre.split(",") if g.strip()])

        warning = mixed_tenant_warning(troot, tenant_id)
        job = Job.init(troot, jid, intake=intake,
                       source_files=[str(d) for d in dests],
                       source_review=source_review)
        # A script the AI writes to read a file is confirmed by a person
        # before ingest uses it (#64).
        job.store.save_control({**job.control,
                                "confirm_intake_scripts": True})
        if skipped:
            job.store.save_control({**job.control, "source_skipped": skipped})
        if language_notes:
            job.store.save_control({**job.control,
                                    "language_notes": language_notes})
        if warning:
            # Surfaced, not swallowed: co-locating two organizations
            # under one root defeats the file boundary.
            job.store.save_control({**job.control,
                                    "tenant_warning": warning})
        if autostart and _sources_ready(job, locales, source_lang):
            run.start(jid)
        return _detail(job, run)

    @app.get("/jobs", response_model=List[JobSummary],
             dependencies=[Depends(require_user)])
    def list_jobs(tenant_id: Optional[str] = Query(None),
                  principal: Principal = Depends(require_principal)
                  ) -> List[JobSummary]:
        """The caller's organization's jobs; every organization's for the
        operator, who may narrow it with `tenant_id`. Anyone else's
        `tenant_id` is ignored (#154)."""
        if principal.is_operator:
            listed = roots.roots()
            if tenant_id:
                listed = {k: v for k, v in listed.items() if k == tenant_id}
        else:
            listed = {principal.tenant_id:
                      roots.root_for(principal.tenant_id, create=False)}
        out: List[JobSummary] = []
        for owner, troot in listed.items():
            for child in sorted(troot.iterdir()) if troot.is_dir() else []:
                if not (child / "job.json").exists():
                    continue
                job = Job(troot, child.name)
                if (job.control.get("tenant_id") or DEFAULT_TENANT) != owner:
                    continue
                out.append(_summary(job, run))
        return out

    @app.post("/jobs/{job_id}/organization", response_model=JobDetail,
              dependencies=[Depends(require_user)])
    def move_job(job: Job = Depends(get_job),
                 tenant_id: str = Body(..., embed=True),
                 principal: Principal = Depends(require_principal)
                 ) -> JobDetail:
        """File a project under another client (operator lead only): its
        folder, deliverables and post-editing sessions move with it, and
        the old organization stops seeing it at once. Refused while the
        job runs, since its worker writes into the folder."""
        if not (principal.is_operator and principal.is_lead):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                "only an Orbit8 lead can move a project to "
                                "another organization")
        target = filing_org(principal, tenant_id)
        source = job.control.get("tenant_id") or DEFAULT_TENANT
        if target == source:
            return _detail(job, run)
        _require_idle(job)
        moved = move_job_folder(job, roots.root_for(target), target,
                                by=principal.username, source=source)
        pe_store.move_job(job.job_id, target)
        return _detail(moved, run)

    @app.get("/jobs/{job_id}", response_model=JobDetail,
             dependencies=[Depends(require_user)])
    def job_detail(job: Job = Depends(get_job)) -> JobDetail:
        return _detail(job, run)

    @app.post("/jobs/{job_id}/approve", response_model=JobDetail,
              dependencies=[Depends(require_user)])
    def approve(body: ApproveIn, job: Job = Depends(get_job),
                user: Optional[str] = Depends(require_user)) -> JobDetail:
        """Clear a gate. The controller refuses any gate that is not the
        pending one, so this cannot skip ahead."""
        if body.gate == "SA":
            # #66: the assigned reviewer or a lead signs the review.
            from .pe_api import is_lead
            reviewer = (job.control.get("source_review") or {}).get("reviewer")
            if not (is_lead(user) or (user and user == reviewer)):
                raise HTTPException(
                    status.HTTP_403_FORBIDDEN,
                    "the source analysis review is approved by its "
                    f"reviewer ({reviewer or 'none assigned'}) or a lead")
        try:
            job.approve(body.gate, by=body.by, note=body.note)
        except ValueError as err:
            raise HTTPException(status.HTTP_409_CONFLICT, str(err))
        run.start(job.job_id)          # a cleared gate may unblock work
        return _detail(job, run)

    @app.post("/jobs/{job_id}/run", response_model=JobDetail,
              dependencies=[Depends(require_user)])
    def run_job(job: Job = Depends(get_job)) -> JobDetail:
        """Resume a job that is idle — after a crash, or a gate opened
        out of band."""
        run.start(job.job_id)
        return _detail(job, run)

    def _require_idle(job: Job) -> None:
        if run.state(job.job_id).status == "running":
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "job is running; wait for it to stop")

    @app.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT,
                dependencies=[Depends(require_user)])
    def delete_job(job: Job = Depends(get_job),
                   operator: Optional[str] = Depends(require_user)) -> None:
        """Delete a job: it leaves every list and route at once and goes
        to the trash, compressed with its post-editing sessions
        (`<jobs>/_trash/`, see trash.py), where a lead can restore it or
        delete it for good. Lead-only (`ORBIT8_PE_LEADS`). Refused while
        a worker is running, since it would be writing into the tree
        being packed."""
        from .pe_api import is_lead
        if not is_lead(operator):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                "only a lead can delete a job")
        _require_idle(job)
        trash.trash_job(job.store.root, job.job_id, store=pe_store,
                        by=operator,
                        about=trash_api.describe(job, _intake_field))

    @app.put("/jobs/{job_id}/source", response_model=JobDetail,
             dependencies=[Depends(require_user)])
    async def replace_source(file: UploadFile = File(...),
                             job: Job = Depends(get_job)) -> JobDetail:
        """Swap the uploaded source file ("renew"). Only allowed before
        ingest has produced `strings`: after that, every downstream
        artifact derives from the old file, and silently swapping it
        would make the tree lie. Later changes belong to the incremental
        drop flow."""
        _require_idle(job)
        if job.store.exists(1, "strings"):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "source already ingested; cannot replace it in place")
        received = job.store.job_dir / "10-received"
        old = [p for p in received.glob("*") if p.is_file()]
        dest = await _save_upload(file, received)
        for path in old:
            if path != dest:
                path.unlink()
        control = job.control
        control["source_files"] = [str(dest)]
        control["source_mappings"] = {}
        job.store.save_control(control)
        return _detail(job, run)

    # --------------------------------------------------------- artifacts

    @app.get("/jobs/{job_id}/artifacts", response_model=List[ArtifactRef],
             dependencies=[Depends(require_user)])
    def list_artifacts(job: Job = Depends(get_job)) -> List[ArtifactRef]:
        """Only stages 4 and 5 are attempt-versioned; the rest write flat
        into `sN/`. `artifact_names` scans attempt directories, so it
        sees nothing for a flat stage — list both shapes."""
        refs: List[ArtifactRef] = []
        for stage in range(8):
            versioned = job.store.artifact_names(stage)
            for name, attempts in sorted(versioned.items()):
                refs.append(ArtifactRef(stage=stage, name=name,
                                        attempts=attempts))
            flat = job.store.job_dir / f"s{stage}"
            if flat.is_dir():
                for artifact in sorted(flat.glob("*.json")):
                    if artifact.stem not in versioned:
                        refs.append(ArtifactRef(stage=stage,
                                                name=artifact.stem,
                                                attempts=[]))
        return refs

    @app.get("/jobs/{job_id}/artifacts/{stage}/{name}",
             dependencies=[Depends(require_user)])
    def get_artifact(stage: int, name: str,
                     attempt: Optional[int] = None,
                     job: Job = Depends(get_job)) -> FileResponse:
        if "/" in name or "\\" in name or ".." in name:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "invalid artifact name")
        # `find_attempt` returns None for an unversioned stage even when
        # the artifact exists, so fall through to the flat path instead
        # of treating None as "missing".
        att = attempt if attempt is not None else job.store.find_attempt(
            stage, name)
        path = job.store.stage_dir(stage, att) / f"{name}.json"
        if not path.exists():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such artifact")
        return FileResponse(path, media_type="application/json",
                            filename=f"{job.job_id}-{stage}-{name}.json")

    # ---------------------------------------------------------- glossary

    @app.post("/jobs/{job_id}/glossary/review",
              dependencies=[Depends(require_user)])
    async def import_glossary_review(
            file: UploadFile = File(...), job: Job = Depends(get_job),
            operator: Optional[str] = Depends(require_user)) -> dict:
        """Apply a filled-in glossary review workbook (before G1).

        422 with `{"detail": {"problems": [...]}}` when the file cannot be
        applied — every problem, with row numbers, and nothing written.
        409 when G1 is already approved, the glossary is not staged yet,
        or the job is running."""
        _require_idle(job)
        with tempfile.TemporaryDirectory() as tmp:
            saved = await _save_upload(file, Path(tmp))
            try:
                return job.import_glossary_review(
                    saved, by=operator or "console")
            except glossary_table.ReviewError as err:
                raise HTTPException(422,
                                    {"problems": err.problems})
            except ValueError as err:
                raise HTTPException(status.HTTP_409_CONFLICT, str(err))

    @app.post("/jobs/{job_id}/glossary/tables",
              dependencies=[Depends(require_user)])
    def build_glossary_tables(job: Job = Depends(get_job)) -> dict:
        """(Re)generate the glossary tables that apply to this job now —
        the review workbook before G1, the locked table after. For jobs
        created before tables existed."""
        root = _project_root(job)
        paths = [str(p.resolve().relative_to(root))
                 for p in job._write_glossary_tables()]
        if not paths:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "no glossary to tabulate yet — it appears once the "
                "glossary stage has run")
        return {"paths": paths}

    # ------------------------------------------------------------- files

    def _project_root(job: Job) -> Path:
        # Same definition the chat tools write against (orchestrator
        # `project_root`), so a path they record resolves here.
        return job.store.root.resolve().parent

    @app.get("/jobs/{job_id}/files", response_model=List[JobFile],
             dependencies=[Depends(require_user)])
    def list_files(job: Job = Depends(get_job)) -> List[JobFile]:
        """Every file of a job in any format: stage artifacts (all
        attempts), the source upload, exports, and deliverables its chat
        tools wrote elsewhere in the project (LQA bug reports, glossary
        sheets, PO deliveries). `/artifacts` lists only stage JSON and is
        kept for older clients."""
        return [JobFile(**e) for e in job_outputs.list_job_files(
            job.store.job_dir, _project_root(job))]

    @app.get("/jobs/{job_id}/files/download",
             dependencies=[Depends(require_user)])
    def download_file(path: str,
                      job: Job = Depends(get_job)) -> FileResponse:
        """Serve one listed file with its real type and name. Only files
        inside this job, or recorded in its output manifest, are served;
        any other path — another job's report, a traversal — is a 404,
        so the route cannot be used to probe the project tree."""
        f = job_outputs.resolve_job_file(job.store.job_dir,
                                         _project_root(job), path)
        if f is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such file")
        return FileResponse(f, media_type=_media_type(f), filename=f.name)

    # The assistant reuses this app's auth and job lookup so it cannot
    # become a way around either.
    register_chat(app, get_job, require_user)
    # Background work reports back in the job's chat when it ends.
    from . import run_reports
    run.on_finished = (lambda job_id, event: run_reports.post(
        app, Job(run.root_of(job_id), job_id), event))
    # Post-editing: one shared database beside the jobs root (on Fly,
    # /data/pe/pe.db) — docs/POST_EDITING.md D2.
    pe_store = PEStore(default_pe_db(root))
    # It holds every organization's segments: private to the service.
    _mark_service_folder(pe_store.path.parent, root)
    register_pe(app, get_job, require_user, pe_store)
    sources_api.register(app, get_job, require_user, run, _save_upload)
    drops_api.register(app, get_job, require_user, run, _save_upload)
    lqa_api.register(app, get_job, require_user, run)
    gaps_api.register(app, get_job, require_user, run)
    source_analysis_api.register(app, get_job, require_user, run)
    references_api.register(app, get_job, require_user, run, _save_upload)
    templates_api.register(app, require_user, require_principal, tenant_root)
    undo_api.register(app, get_job, require_user, run)
    timeline_api.register(app, get_job, require_user, _media_type)
    lqa_rules_api.register(app, get_job, require_user, run)
    source_issues_api.register(app, get_job, require_user, run)
    glossary_history_api.register(app, get_job, require_user)
    translations_api.register(app, get_job, require_user)
    pilot_api.register(app, get_job, require_user)
    unmet_api.register(app, get_job, require_user, managed_roots)
    trash_api.register(app, require_user, managed_roots,
                       lambda job: _detail(job, run), _intake_field)

    return app


#: Path parameters that name something an organization owns. Any route
#: with one is checked by `tenant_guard` before it runs.
OWNED_PATH_PARAMS = frozenset({"job_id", "session_id", "segment_id",
                               "assignment_id"})

#: The routes' own not-found wording, so an id the caller may not see
#: reads exactly like one that does not exist.
_NOT_FOUND = {"job_id": "no such job: {}",
              "session_id": "no post-editing session {}",
              "segment_id": "no segment {}",
              "assignment_id": "assignment {} not found"}

#: Reached before anyone signs in (the Gatekeeper lets them through).
UNGUARDED = limits.OPEN_PATHS | limits.SIGN_IN_PATHS

#: Everything a contractor account may call: its own account, and the
#: post-editing screens for the work assigned to it. `tenant_guard` also
#: checks every session, segment and assignment id against their
#: assignments. Fail closed: a route added later is not on this list, so
#: contractors cannot reach it until someone decides they should.
CONTRACTOR_ROUTES = frozenset({
    ("GET", "/auth/me"), ("PATCH", "/auth/me"),
    ("POST", "/auth/logout"), ("POST", "/auth/logout-all"),
    ("POST", "/auth/password"), ("GET", "/auth/sessions"),
    ("DELETE", "/auth/sessions/{sid}"), ("GET", "/orgs"),
    ("GET", "/pe/my-work"), ("GET", "/pe/people"),
    ("GET", "/pe/sessions/{session_id}"),
    ("GET", "/pe/sessions/{session_id}/segments"),
    ("GET", "/pe/sessions/{session_id}/assignments"),
    ("POST", "/pe/sessions/{session_id}/bulk-confirm"),
    ("POST", "/pe/sessions/{session_id}/source-issues"),
    ("GET", "/pe/segments/{segment_id}"),
    ("PUT", "/pe/segments/{segment_id}"),
    ("GET", "/pe/segments/{segment_id}/revisions"),
    ("GET", "/pe/segments/{segment_id}/assist"),
    ("GET", "/pe/segments/{segment_id}/source-issues"),
    ("POST", "/pe/segments/{segment_id}/source-issues"),
    ("GET", "/pe/segments/{segment_id}/glossary-flags"),
    ("POST", "/pe/segments/{segment_id}/glossary-flags"),
    ("POST", "/pe/segments/{segment_id}/suggest"),
    ("POST", "/pe/segments/{segment_id}/lock"),
    ("DELETE", "/pe/segments/{segment_id}/lock"),
    ("POST", "/pe/segments/{segment_id}/review"),
    ("POST", "/pe/assignments/{assignment_id}/submit"),
    ("POST", "/pe/assignments/{assignment_id}/finish-review"),
})


#: Text files whose absolute paths are rewritten when a job moves (the
#: job records its sources by absolute path in job.json).
_PATH_FILES = {".json", ".jsonl", ".md", ".txt", ".yaml", ".yml", ".csv"}


def move_job_folder(job: Job, dest_root: Path, tenant_id: str, *,
                    by: Optional[str], source: str) -> Job:
    """Move a job's folder into another organization's jobs root and make
    it that organization's: paths inside its text files follow the move,
    and job.json records the new owner and the move."""
    src = job.store.job_dir
    dest = Path(dest_root) / job.job_id
    if dest.exists():
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"{job.job_id} already exists there")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    olds = {str(src), str(src.resolve())}
    for path in dest.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in _PATH_FILES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        new = text
        for old in olds:
            new = new.replace(old, str(dest))
        if new != text:
            path.write_text(new, encoding="utf-8")
    moved = Job(Path(dest_root), job.job_id)
    control = moved.control
    history = list(control.get("organization_moves", []))
    history.append({"from": source, "to": tenant_id, "by": by,
                    "at": datetime.now(timezone.utc).isoformat(
                        timespec="seconds")})
    moved.store.save_control({**control, "tenant_id": tenant_id,
                              "organization_moves": history})
    return Job(Path(dest_root), job.job_id)


def _mark_service_folder(folder: Path, jobs_root: Path) -> None:
    """Mark a database's folder private to the service — unless it holds
    the jobs (a database configured straight into /data must not make the
    whole project unreadable to the agent)."""
    folder, jobs = Path(folder).resolve(), Path(jobs_root).resolve()
    if jobs == folder or jobs.is_relative_to(folder):
        logging.getLogger(__name__).warning(
            "%s holds the jobs root; not marking it private. Give the "
            "service databases their own folder.", folder)
        return
    mark_private(folder)


def _sources_ready(job: Job, locales, source_lang: str) -> bool:
    """Start right away only when every file reads without help: a
    spreadsheet whose columns are a guess waits for a person."""
    from .. import source_formats as sf
    from .. import intake_review
    paths = [Path(p) for p in job.control.get("source_files", [])]
    data = sf.inspect_many(paths, names={}, mappings={},
                           source_lang=source_lang)
    return intake_review.apply(job, data, paths)["ready"]


async def _save_upload(file: UploadFile, received: Path) -> Path:
    """Stream an upload into `received`, enforcing the size cap while
    writing. On overflow the partial file is removed and 413 raised."""
    received.mkdir(parents=True, exist_ok=True)
    name = safe_filename_part(Path(file.filename or "").name,
                              fallback="source.bin")
    dest = received / name
    n = 2
    while dest.exists():                       # two uploads, one name
        dest = received / f"{Path(name).stem}-{n}{Path(name).suffix}"
        n += 1
    written = 0
    try:
        with dest.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status.HTTP_413_CONTENT_TOO_LARGE,
                        f"upload exceeds {MAX_UPLOAD_BYTES} bytes")
                out.write(chunk)
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise
    limits.check_archive(dest)
    return dest


# ------------------------------------------------------------- rendering

def _stage_out(job: Job) -> StageOut:
    stage = job.derive()
    return StageOut(phase=stage.phase, action=stage.action, gate=stage.gate,
                    target=stage.target, detail=stage.detail)


def _summary(job: Job, run: JobRunner) -> JobSummary:
    control = job.control
    state = run.state(job.job_id)
    tenant_id = control.get("tenant_id", "default")
    name_of = getattr(run, "org_name", None)
    return JobSummary(
        job_id=job.job_id,
        tenant_id=tenant_id,
        tenant_name=name_of(tenant_id) if name_of else None,
        created_at=control.get("created_at"),
        game=_intake_field(job, "game"),
        stage=_stage_out(job),
        run_state=state.status,
        run_error=state.error)


def _detail(job: Job, run: JobRunner) -> JobDetail:
    control = job.control
    state = run.state(job.job_id)
    locales = _intake_field(job, "target_locales") or []
    return JobDetail(
        **_summary(job, run).model_dump(),
        source_lang=_intake_field(job, "source_lang"),
        target_locales=locales,
        approvals=control.get("approvals", {}),
        revocations=control.get("revocations", []),
        language_notes=control.get("language_notes", []),
        progress=state.progress,
        run=(RunInfo(started_at=state.started_at,
                     step_started_at=state.step_started_at,
                     steps_done=state.steps_done)
             if state.started_at else None),
        locales=[LocaleProgress(**p) for p in locale_progress(job, locales)],
        **_version(job), **_gate_checks(job))


def _version(job: Job) -> dict:
    from .. import drop_apply
    rnd = drop_apply.current(job)
    if not rnd:
        return {}
    work = drop_apply.work_uids(job)
    return {"source_version": rnd["n"],
            "version_strings": len(work) if work is not None else None}


def _gate_checks(job: Job) -> dict:
    """Never let a check take the job page down."""
    try:
        gate = job.derive().gate
        if not gate:
            return {}
        return {"gate_warnings": job.gate_warnings(gate),
                "gate_blockers": job.gate_blockers(gate)}
    except Exception:
        return {}


def _intake_field(job: Job, field: str):
    """Read one field off the intake artifact, tolerating its absence —
    a job whose intake failed to write should still list, not 500."""
    try:
        brief = job.store.read(0, "intake", IntakeBrief)
    except Exception:
        return None
    return getattr(brief, field, None)
