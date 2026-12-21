"""HTTP routes for the post-editing workbench (docs/POST_EDITING.md §5).

The server layer is where the PE store meets a job: it may look jobs up
(same auth, same `get_job` as every other route), but the store itself
never imports the controller or the agent.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import (Depends, File, Form, HTTPException, Query, Request,
                     UploadFile, status)
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .. import glossary_flags, glossary_history, glossary_log, source_issues
from ..controller import Job
from ..llm import build_provider
from ..pe import ai as pe_ai
from ..pe import files as pe_files
from ..pe import qa as pe_qa
from ..pe import source as pe_source
from ..pe import tm as pe_tm
from ..pe import assign as pe_assign
from ..pe.store import (BULK_MAX, SESSION_OPEN, SESSION_SUBMITTED, Conflict,
                        Forbidden, Invalid, Locked, NotFound, PEStore)
from ..safe_names import is_locale, safe_filename_part
from . import limits

#: Standalone sessions (made from an uploaded file, no job) use this
#: job_id prefix; everything job-specific is skipped for them.
FILE_JOB_PREFIX = "file:"
MAX_UPLOAD_BYTES = 20 * 1024 * 1024


# ------------------------------------------------------------ wire types

class SessionIn(BaseModel):
    #: The target language being post-edited.
    locale: str
    #: sentence (the job's translated strings) | glossary (its terms)
    kind: str = "sentence"
    #: The language editors read as the source. Omitted or the job's own
    #: source language = no pivot; another target language of the job =
    #: pivot (its translations are shown, the original kept beside them).
    source_lang: Optional[str] = None
    #: sentences only: mtpe_queue (routed to post-editing or LQA-flagged) | all
    #: | version (the new, changed and returned strings of this version of
    #: the sources, #125)
    scope: str = "mtpe_queue"
    title: Optional[str] = None
    #: glossary only: just the terms flagged in sentence post-editing
    #: (open flags no other open session holds), instead of every term.
    flagged_only: bool = False


class Progress(BaseModel):
    untouched: int = 0
    draft: int = 0
    confirmed: int = 0
    rejected: int = 0
    removed: int = 0


class SessionOut(BaseModel):
    id: str
    tenant_id: str
    job_id: str
    locale: str
    source_lang: Optional[str] = None
    title: Optional[str] = None
    #: sentences: mtpe_queue | all | version · glossary: which glossary was loaded
    #: (staged = before G1, v1/v2… = a frozen version)
    scope: str
    kind: str = "sentence"
    #: Set when editors read a pivot language instead of the job's source.
    pivot_lang: Optional[str] = None
    status: str
    segment_count: int
    created_by: Optional[str] = None
    created_at: str
    submitted_by: Optional[str] = None
    submitted_at: Optional[str] = None
    approved_by: Optional[str] = None
    approved_at: Optional[str] = None
    progress: Progress
    #: Stage 6: set once an approved session has been written into its job
    #: — what was applied, skipped, and (glossary) the new version and the
    #: review session it opened.
    written_back_at: Optional[str] = None
    written_back_by: Optional[str] = None
    write_back: Optional[Dict[str, Any]] = None
    #: Why approval did not write back (retry with POST …/write-back).
    write_back_error: Optional[str] = None


class SegmentIssueIn(BaseModel):
    category: str
    note: str
    suggested_fix: str = ""


class SelectionIssueIn(BaseModel):
    """One dev query to the client on many segments (#176): the chosen ones,
    or every one matching the list's filter. In glossary post-editing it is
    about the chosen terms (every string using them)."""
    segment_ids: Optional[List[int]] = None
    statuses: Optional[List[str]] = None
    q: Optional[str] = None
    has_findings: bool = False
    assignment: Optional[int] = None
    priors: Optional[List[str]] = None
    category: str
    question: str
    title: str = ""
    handling: str = ""
    priority: Optional[str] = None
    suggested_fix: str = ""


class SegmentOut(BaseModel):
    id: int
    session_id: str
    seq: int
    uid: str
    keys: List[str] = Field(default_factory=list)
    context: Optional[str] = None
    domain: Optional[str] = None
    string_type: Optional[str] = None
    source: str
    #: The job's original source, when `source` is shown in a pivot language.
    original_source: Optional[str] = None
    #: Added by an editor during this glossary session (no MT behind it).
    added: bool = False
    #: The editor's note on this segment.
    note: Optional[str] = None
    #: How a glossary conflict was settled: same_term | separate_term |
    #: not_a_term.
    resolution: Optional[str] = None
    mt_target: str
    mtpe_reason: Optional[str] = None
    #: Where the translation came from before this session (#175): locked
    #: | confirmed | tm | previous | memory; "" or None = translated for
    #: this job. `prior_detail` names the file, match or version.
    prior: Optional[str] = None
    prior_detail: Optional[str] = None
    findings: List[Dict[str, Any]] = Field(default_factory=list)
    #: Deterministic QA of the current target (same checks as LQA Tier 1),
    #: refreshed on every save.
    qa: List[Dict[str, Any]] = Field(default_factory=list)
    #: Similar strings (same template family as LQA and MT batching) share
    #: a family id; None for a string like no other.
    family: Optional[str] = None
    family_size: int = 1
    #: Stage 7: the assignment this segment belongs to, and its review.
    assignment_id: Optional[int] = None
    #: accepted | returned | None (not reviewed)
    review_status: Optional[str] = None
    review_note: Optional[str] = None
    target: str
    status: str
    version: int
    lock_by: Optional[str] = None
    lock_until: Optional[float] = None
    updated_by: Optional[str] = None
    updated_at: Optional[str] = None
    time_spent_ms: int = 0


class SegmentPage(BaseModel):
    total: int
    offset: int
    limit: int
    items: List[SegmentOut]
    #: The whole session's segments by `prior` (#175), for the filter.
    priors: Dict[str, int] = Field(default_factory=dict)


class SaveIn(BaseModel):
    target: str
    #: draft | confirmed | rejected | removed (glossary: drop the term)
    status: str
    #: The segment `version` this edit started from. A stale one is
    #: refused with 409 and the current segment.
    base_version: int
    origin: str = "human"
    origin_detail: Optional[Dict[str, Any]] = None
    #: Editing time since the last save, measured by the client.
    time_spent_ms: int = 0
    #: Omitted keeps the current note / resolution; "" clears it.
    note: Optional[str] = None
    resolution: Optional[str] = None


class GlossaryFlagIn(BaseModel):
    #: The term as it appears in the string's source (original language).
    term: str
    #: What it should be; needed for a term the glossary does not have.
    suggestion: str = ""
    note: str = ""


class RestoreIn(BaseModel):
    locale: str
    #: the earlier version to take the terms' values from
    from_version: int
    terms: List[str]
    source_lang: Optional[str] = None


class GlossaryFlagUpdate(BaseModel):
    #: open | dismissed
    status: str


class TermIn(BaseModel):
    term: str
    target: str
    type: str = "other"
    context: Optional[str] = None
    note: Optional[str] = None


class RevisionOut(BaseModel):
    id: int
    segment_id: int
    version: int
    previous_target: str
    target: str
    status: str
    origin: str
    origin_detail: Optional[Dict[str, Any]] = None
    edit_distance: float
    edit_from_mt: float
    note: Optional[str] = None
    resolution: Optional[str] = None
    qa: List[Dict[str, Any]] = Field(default_factory=list)
    time_spent_ms: int
    by: Optional[str] = None
    at: str


class EventOut(BaseModel):
    id: int
    kind: str
    by: Optional[str] = None
    at: str
    note: Optional[str] = None
    detail: Optional[Dict[str, Any]] = None


class TermRef(BaseModel):
    term: str
    translation: str
    type: str = "other"
    #: Locked = a human ratified it; otherwise a preferred rendering.
    locked: bool = False
    #: Whether the required translation already appears in the target.
    in_target: bool = False


class TMMatch(BaseModel):
    #: The matched source, in the job's original source language.
    source: str
    target: str
    #: 100 = identical source; fuzzy matches 70–99.
    score: int
    #: pe = confirmed in a post-editing session of this job; human = a G3
    #: post-edit in the job TM; machine = an accepted machine translation.
    origin: str
    by: Optional[str] = None
    at: Optional[str] = None
    #: Locked glossary terms of this segment the match's translation does
    #: not follow: term → required rendering (#168). Empty when it does.
    breaks: Dict[str, str] = Field(default_factory=dict)
    #: [[op, text], …] from the TM source to this segment's source:
    #: equal | insert (only in this segment) | delete (only in the match).
    diff: List[List[str]] = Field(default_factory=list)


class AIBudget(BaseModel):
    """Tokens spent on AI suggestions vs. the limits (stage 5)."""
    session_used: int = 0
    session_limit: int = 0
    user_used: int = 0
    user_limit: int = 0


class SuggestIn(BaseModel):
    #: What the editor wants changed, e.g. "shorter", "more formal".
    instruction: str = ""


class AISuggestion(BaseModel):
    target: str
    note: str = ""
    #: Tier-1 QA of this suggestion; ok = no HIGH finding.
    qa: List[Dict[str, Any]] = Field(default_factory=list)
    ok: bool = True


class SuggestOut(BaseModel):
    suggestions: List[AISuggestion] = Field(default_factory=list)
    #: provider/model — recorded as origin_detail when one is used.
    model: str
    #: True when an identical request was answered from the cache
    #: (no model call, no tokens).
    cached: bool = False
    tokens: int = 0
    budget: AIBudget


class AssistOut(BaseModel):
    """What the editor shows beside one segment: glossary terms and QA
    (stage 3), translation-memory matches (stage 4); AI suggestions join
    here in stage 5."""
    terms: List[TermRef] = Field(default_factory=list)
    qa: List[Dict[str, Any]] = Field(default_factory=list)
    tm: List[TMMatch] = Field(default_factory=list)
    #: AI suggestion budget (no model is called by this endpoint).
    ai_budget: Optional[AIBudget] = None
    #: staged | v1, v2… — which glossary the terms came from; None if the
    #: job has no glossary yet.
    glossary: Optional[str] = None


class ExportIn(BaseModel):
    #: xlsx (PE form) | jsonl (bilingual) | po (patched .po delivery)
    format: str = "xlsx"


class ExportedFile(BaseModel):
    name: str
    #: GET /pe/sessions/{id}/download?name=… serves it.
    download: str
    #: Where it was also written for the job's Files list (job sessions).
    path: Optional[str] = None


class ExportOut(BaseModel):
    files: List[ExportedFile] = Field(default_factory=list)
    #: .po delivery: what deliver_from_review reported.
    report: Optional[Dict[str, Any]] = None


class AssignmentPart(BaseModel):
    assignee: str
    reviewer: Optional[str] = None
    name: Optional[str] = None


class AssignIn(BaseModel):
    #: count (N parts, families kept together) | range | type
    mode: str = "count"
    #: range mode: 1-based inclusive row ranges
    ranges: List[List[int]] = Field(default_factory=list)
    #: One per part, in order. count mode: the number of people = parts.
    assignments: List[AssignmentPart] = Field(default_factory=list)


class PreviewIn(BaseModel):
    mode: str = "count"
    parts: int = 2
    ranges: List[List[int]] = Field(default_factory=list)


class PreviewPart(BaseModel):
    name: str
    size: int
    #: first and last row (1-based, file order)
    rows: List[int]


class AssignmentUpdate(BaseModel):
    assignee: Optional[str] = None
    #: "" clears it
    reviewer: Optional[str] = None
    name: Optional[str] = None


class ReviewIn(BaseModel):
    #: accepted | returned (returned needs a note)
    verdict: str
    note: Optional[str] = None


class FinishReviewIn(BaseModel):
    #: Accept every segment not reviewed yet.
    accept_rest: bool = False


class NoteIn(BaseModel):
    note: Optional[str] = None


class BulkConfirmIn(BaseModel):
    """Confirm many segments as they stand (#69): the chosen ones, or every
    one matching the list's filter. Preview first (dry_run), then send the
    preview's `versions` back as `expect` to confirm exactly those."""
    segment_ids: Optional[List[int]] = None
    statuses: Optional[List[str]] = None
    q: Optional[str] = None
    has_findings: bool = False
    assignment: Optional[int] = None
    #: Where the translation came from (#175): locked, tm, …, or none.
    priors: Optional[List[str]] = None
    #: confirm, or (glossary sessions) remove the terms (#176).
    action: str = "confirm"
    #: Also confirm segments with LQA or QA findings (never a high QA
    #: issue without a note).
    include_flagged: bool = False
    dry_run: bool = True
    #: {segment_id: version} from the preview.
    expect: Optional[Dict[str, int]] = None


class BulkSkip(BaseModel):
    reason: str
    label: str
    count: int
    #: The first rows skipped for this reason (1-based).
    rows: List[int] = Field(default_factory=list)


class BulkConfirmOut(BaseModel):
    dry_run: bool
    action: str = "confirm"
    considered: int
    confirmed: int
    segment_ids: List[int] = Field(default_factory=list)
    versions: Dict[str, int] = Field(default_factory=dict)
    already: int = 0
    skipped: List[BulkSkip] = Field(default_factory=list)


# ---------------------------------------------------------------- routes

def _csv(value: Optional[str]) -> Optional[List[str]]:
    if not value:
        return None
    return [v.strip() for v in value.split(",") if v.strip()] or None


def _http(err: Exception) -> HTTPException:
    """Map store refusals onto HTTP. A stale save carries the current
    segment so the editor can show both versions instead of guessing."""
    if isinstance(err, NotFound):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(err))
    if isinstance(err, Locked):
        return HTTPException(status.HTTP_423_LOCKED, {
            "message": str(err), "lock_by": err.holder,
            "lock_until": err.until})
    if isinstance(err, Conflict):
        return HTTPException(status.HTTP_409_CONFLICT, {
            "message": str(err), "current": err.current, **err.detail})
    if isinstance(err, Invalid):
        return HTTPException(status.HTTP_400_BAD_REQUEST, str(err))
    if isinstance(err, Forbidden):
        return HTTPException(status.HTTP_403_FORBIDDEN, str(err))
    raise err


def leads() -> List[str]:
    """ORBIT8_PE_LEADS: who may split, assign, approve and review anything.
    Unset = everyone is a lead (a small team keeps today's behaviour)."""
    return [u.strip() for u in os.environ.get("ORBIT8_PE_LEADS", "").split(",")
            if u.strip()]


#: username -> role, from the account store (#155); set by create_app.
_role_lookup = None


def set_role_lookup(lookup) -> None:
    global _role_lookup
    _role_lookup = lookup


def is_lead(user: Optional[str]) -> bool:
    """Leads (and admins) split, assign, approve, review and delete.

    With accounts, the role is the account's: a user without one is not a
    lead (fail closed). `ORBIT8_PE_LEADS` still decides the roles of the
    accounts seeded from `ORBIT8_BASIC_AUTH`, at every start. Without
    accounts (auth off: local development) everyone is a lead.
    """
    if user is None:
        return True
    if _role_lookup is not None:
        return _role_lookup(user) in ("lead", "admin")
    configured = leads()
    return not configured or user in configured


def _caller(request: Request):
    """The signed-in Principal (user, organization, role)."""
    return request.app.state.auth.principal(request)


def _mine(store: PEStore, principal, session_id: str) -> List[int]:
    """The assignments in this session a contractor edits or reviews."""
    return [a["id"] for a in store.work_of(principal.username)
            if a["session_id"] == session_id]


def _for_caller(session: dict, principal) -> dict:
    """A session as the caller may see it: a contractor is not told which
    organization the work is for."""
    if principal.is_contractor:
        return {**session, "tenant_id": ""}
    return session


def assignable(app, principal, owner: str) -> Optional[Dict[str, str]]:
    """Who the caller may assign in a session of organization `owner`:
    username -> kind of their organization. The owner's own people, and
    for the operator also its staff and every contractor. None when
    accounts are off (anyone may be named)."""
    if not app.state.auth.enabled:
        return None
    accounts = app.state.accounts
    kinds = {t["id"]: t["kind"] for t in accounts.tenants()}
    orgs = {owner}
    if principal.is_operator:
        orgs |= {t for t, k in kinds.items()
                 if k in ("operator", "contractor")}
    return {u["username"]: kinds.get(u["tenant_id"], "client")
            for org in sorted(orgs) for u in accounts.users(org)
            if not u["disabled"]}


def register(app, get_job, require_user, store: PEStore) -> None:
    app.state.pe_store = store

    def require_lead(user: Optional[str], what: str) -> None:
        if not is_lead(user):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                f"only a lead can {what}")

    def context(segment_id: int):
        """The segment, its session, and the job's glossary for the
        session's language — everything QA and the glossary panel need."""
        segment = call(store.segment, segment_id)
        session = call(store.session, segment["session_id"])
        job = job_for(session)
        if job is None:                    # standalone file session
            return segment, session, None, "", None
        intake = _intake(job)
        glossary, which = pe_qa.load_glossary(
            job.store.job_dir, session["locale"], intake.get("game", ""))
        return segment, session, glossary, which, job

    def job_for(session: dict):
        """The session's job, or None for a standalone file session."""
        if session["job_id"].startswith(FILE_JOB_PREFIX):
            return None
        # The session's own organization: the tenant guard has already
        # checked it is the caller's.
        return app.state.load_job(session["job_id"],
                                  session.get("tenant_id") or "default")

    def run_qa(segment, session, glossary, target):
        return pe_qa.check(segment, target, kind=session["kind"],
                           source_lang=session.get("source_lang") or "",
                           locale=session["locale"], glossary=glossary)

    def tm_matches(segment, session, job, glossary=None):
        if session["kind"] != "sentence":
            return []
        indexes = [pe_tm.Index(store.confirmed_pairs(
            session["job_id"], session["locale"],
            exclude_segment=segment["id"]))]
        if job is not None:
            indexes.append(pe_tm.job_tm(job.store.job_dir / "assets" / "tm.db",
                                        session["locale"]))
        matches = pe_tm.suggest(pe_qa.source_of(segment),
                                mt_target=segment["mt_target"],
                                indexes=indexes)
        # A match that breaks a locked term is shown with a warning (#168).
        for match in matches:
            match["breaks"] = pe_qa.tm_breaks(
                glossary, segment, match["target"],
                source_lang=session.get("source_lang") or "",
                locale=session["locale"])
        return matches

    def ai_budget(session_id: str, user: Optional[str]) -> AIBudget:
        since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(
            timespec="seconds")
        spent = store.ai_spent(session_id=session_id, by=user, since=since)
        return AIBudget(
            session_used=spent["session"],
            session_limit=int(os.environ.get(
                "ORBIT8_PE_AI_SESSION_TOKENS", "200000")),
            user_used=spent["user"],
            user_limit=int(os.environ.get(
                "ORBIT8_PE_AI_USER_DAY_TOKENS", "100000")))

    def ai_provider():
        """The model for suggestions: app.state.pe_ai_provider (a factory —
        tests script one), else ORBIT8_PE_AI_PROVIDER / ORBIT8_PROVIDER."""
        factory = getattr(app.state, "pe_ai_provider", None)
        try:
            if factory is not None:
                return factory()
            return build_provider(
                os.environ.get("ORBIT8_PE_AI_PROVIDER")
                or os.environ.get("ORBIT8_PROVIDER", "deepseek"),
                model=(os.environ.get("ORBIT8_PE_AI_MODEL")
                       or os.environ.get("ORBIT8_MODEL") or None))
        except Exception as err:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                f"AI suggestions are not configured: "
                                f"{err}") from None

    def style_of(job) -> Optional[dict]:
        from ..schemas import StyleBrief
        if job is None:
            return None
        try:
            return job.store.read(2, "style_brief", StyleBrief).model_dump()
        except Exception:
            return None                  # no brief yet: suggest without it

    def call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (NotFound, Locked, Conflict, Invalid, Forbidden) as err:
            raise _http(err) from None

    @app.post("/jobs/{job_id}/pe/sessions", response_model=SessionOut,
              status_code=status.HTTP_201_CREATED,
              dependencies=[Depends(require_user)])
    def create_session(body: SessionIn, job: Job = Depends(get_job),
                       user: Optional[str] = Depends(require_user)):
        """Snapshot the job's segments for this locale into a new session.
        409 when an open or submitted session already covers the locale."""
        intake = _intake(job)
        targets = intake.get("target_locales", [])
        original = intake.get("source_lang")
        if body.locale not in targets:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"{body.locale!r} is not a target locale "
                                f"of this job")
        pivot = (body.source_lang
                 if body.source_lang and body.source_lang != original
                 else None)
        if pivot is not None and (pivot not in targets
                                  or pivot == body.locale):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"source {pivot!r} must be {original!r} or another target "
                f"language of this job ({', '.join(t for t in targets if t != body.locale)})")
        missing: Dict[str, list] = {}
        used: List[str] = []
        try:
            if body.kind == "glossary":
                segments, which = pe_source.glossary_segments(
                    job.store.job_dir, body.locale, pivot)
                scope = which
                flags = glossary_flags.pending(job, body.locale,
                                               session_active)
                segments, missing, used = glossary_flags.apply_to_session(
                    segments, flags, only_flagged=body.flagged_only)
                if body.flagged_only and not used:
                    raise pe_source.SourceError(
                        f"no open glossary flags for {body.locale}")
            elif body.kind == "sentence":
                only = None
                if body.scope == "version":
                    from ..drop_apply import work_uids
                    only = work_uids(job)
                    if only is None:
                        raise pe_source.SourceError(
                            "this job is on the first version of its "
                            "sources; use scope 'all'")
                segments = pe_source.job_segments(
                    job.store.job_dir, body.locale, body.scope, pivot,
                    uids=only)
                scope = body.scope
            else:
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                    "kind must be sentence or glossary")
        except pe_source.SourceError as err:
            raise HTTPException(status.HTTP_409_CONFLICT, str(err))
        title = body.title
        if title is None and body.kind == "glossary" and body.flagged_only:
            title = (f"{job.job_id} · flagged terms · "
                     f"{pivot or original or '?'}→{body.locale}")
        session = call(store.create_session,
                       tenant_id=job.control.get("tenant_id") or "default",
                       job_id=job.job_id, locale=body.locale,
                       source_lang=original, scope=scope, kind=body.kind,
                       pivot_lang=pivot, segments=segments, by=user,
                       title=title)
        if body.kind != "glossary":
            return session
        # Terms flagged as missing come in as added terms, with the
        # editor's suggestion as the translation to confirm or change.
        for term, group in missing.items():
            first = group[0]
            notes = "; ".join(dict.fromkeys(
                f"{f['by'] or 'someone'}: {f['note']}" for f in group
                if f["note"]))
            try:
                store.add_term(
                    session["id"], term=term, target=first["suggestion"],
                    context=first["source"],
                    note=("flagged as missing in sentence post-editing"
                          + (f" — {notes}" if notes else ""))[:1000],
                    by=user)
            except (Conflict, Invalid):
                pass                  # already a row, or nothing to add
        glossary_flags.picked_up(job, used, session["id"])
        return call(store.session, session["id"])

    @app.post("/jobs/{job_id}/glossary/restore", response_model=SessionOut,
              status_code=status.HTTP_201_CREATED,
              dependencies=[Depends(require_user)])
    def restore_glossary_terms(body: RestoreIn, job: Job = Depends(get_job),
                               user: Optional[str] = Depends(require_user)):
        """Restore terms to their value in an earlier version: a glossary
        session of just those terms, each set to its old value as a draft
        (or marked removed, or added back). Nothing changes until a person
        confirms the terms and the session is approved — then v<N+1>, as
        for any glossary session."""
        from .glossary_history_api import check_locale
        locale = check_locale(job, body.locale)
        try:
            latest, plan = glossary_history.restore_plan(
                job, locale, body.from_version, body.terms)
        except glossary_history.HistoryError as err:
            raise HTTPException(status.HTTP_409_CONFLICT, str(err)) from None
        intake = _intake(job)
        original = intake.get("source_lang")
        try:
            segments, which = pe_source.glossary_segments(
                job.store.job_dir, locale)
        except pe_source.SourceError as err:
            raise HTTPException(status.HTTP_409_CONFLICT, str(err)) from None
        rows = {r["term"].lower(): r for r in plan}
        chosen = []
        for seg in segments:
            row = rows.get(seg["uid"][len("term:"):].lower())
            if row and row["action"] != "readd":
                chosen.append({**seg, "mtpe_reason": "restore",
                               "findings": [
                                   *(seg.get("findings") or []),
                                   glossary_history.restore_finding(
                                       row, body.from_version, latest)]})
        session = call(
            store.create_session,
            tenant_id=job.control.get("tenant_id") or "default",
            job_id=job.job_id, locale=locale, source_lang=original,
            scope=which, kind="glossary", pivot_lang=None, segments=chosen,
            by=user,
            title=f"{job.job_id} · restore from v{body.from_version} · "
                  f"{original or '?'}→{locale}")
        # The session starts from the newest values (its snapshot, so the
        # write-back sees no change made meanwhile); the old values go in
        # as each term's first edit, marked as a restore.
        items: Dict[str, dict] = {}
        while True:                               # pages of 500
            page = store.segments(session["id"], order="file",
                                  offset=len(items), limit=500)
            items.update((seg["uid"], seg) for seg in page["items"])
            if not page["items"] or len(items) >= page["total"]:
                break
        detail = {"restore_from": f"v{body.from_version}"}
        for row in plan:
            if row["action"] == "readd":
                entry = row["entry"]
                try:
                    store.add_term(
                        session["id"], term=row["term"],
                        target=row["old"]["translation"],
                        term_type=entry.get("type") or "other",
                        context=entry.get("context_sample"),
                        note=f"restore from v{body.from_version}: removed "
                             f"after it", by=user)
                except (Conflict, Invalid):
                    pass
                continue
            seg = items.get(f"term:{row['term']}")
            if seg is None:
                continue
            if row["action"] == "remove":
                store.save(seg["id"], target=seg["target"], status="removed",
                           base_version=seg["version"], by=user,
                           origin_detail=detail,
                           note=f"restore from v{body.from_version}: added "
                                f"after it")
            else:
                store.save(seg["id"], target=row["old"]["translation"],
                           status="draft", base_version=seg["version"],
                           by=user, origin_detail=detail,
                           note=f"restore from v{body.from_version}")
        glossary_log.append(job, "restore_started", by=user, locale=locale,
                            from_version=f"v{body.from_version}",
                            newest=f"v{latest}", session_id=session["id"],
                            terms=[f"{r['term']} ({r['action']})"
                                   for r in plan])
        return call(store.session, session["id"])

    def session_active(session_id: str) -> bool:
        """Is this glossary session still open or submitted? A flag it
        picked up is not offered to another session meanwhile."""
        try:
            return store.session(session_id)["status"] in (
                SESSION_OPEN, SESSION_SUBMITTED)
        except NotFound:
            return False

    @app.get("/jobs/{job_id}/pe/sessions", response_model=List[SessionOut],
             dependencies=[Depends(require_user)])
    def job_sessions(job: Job = Depends(get_job)):
        return store.sessions_for_job(job.job_id)

    @app.get("/pe/sessions/{session_id}", response_model=SessionOut,
             dependencies=[Depends(require_user)])
    def get_session(session_id: str, principal=Depends(_caller)):
        return _for_caller(call(store.session, session_id), principal)

    @app.get("/pe/sessions/{session_id}/events",
             response_model=List[EventOut],
             dependencies=[Depends(require_user)])
    def session_events(session_id: str):
        return call(store.events, session_id)

    @app.get("/pe/sessions/{session_id}/segments", response_model=SegmentPage,
             dependencies=[Depends(require_user)])
    def list_segments(session_id: str,
                      status_filter: Optional[str] = Query(None, alias="status"),
                      q: Optional[str] = None, offset: int = 0,
                      limit: int = 100, has_findings: bool = False,
                      order: str = "family",
                      assignment: Optional[int] = None,
                      prior: Optional[str] = None,
                      principal=Depends(_caller)):
        """`has_findings=true`: only segments with findings — for glossary
        sessions, the terms with a conflict. `order`: family (default —
        similar strings next to each other) | file (job order). A
        contractor sees only the segments of their own assignments."""
        if principal.is_contractor:
            mine = _mine(store, principal, session_id)
            assignment = ([assignment] if assignment in mine else []) \
                if assignment is not None else mine
        statuses = ([s.strip() for s in status_filter.split(",") if s.strip()]
                    if status_filter else None)
        if offset == 0:
            fill_priors(session_id)
        return call(store.segments, session_id, statuses=statuses, query=q,
                    offset=offset, limit=limit, has_findings=has_findings,
                    order=order, assignment_id=assignment,
                    priors=_csv(prior))

    def fill_priors(session_id: str) -> None:
        """Where each translation came from (#175), read from the job when
        the session's reading is missing or stale (a file session has no
        earlier source)."""
        if not call(store.needs_priors, session_id):
            return
        session = call(store.session, session_id)
        job = job_for(session)
        by_uid = {}
        if job is not None:
            try:
                by_uid = pe_source.priors(job.store.job_dir,
                                          session["locale"], session["kind"])
            except (OSError, ValueError):
                return  # try again next time
        store.fill_priors(session_id, by_uid)

    @app.post("/pe/sessions/{session_id}/terms", response_model=SegmentOut,
              status_code=status.HTTP_201_CREATED,
              dependencies=[Depends(require_user)])
    def add_term(session_id: str, body: TermIn,
                 user: Optional[str] = Depends(require_user)):
        """Add a term to an open glossary session (409 if already there)."""
        return call(store.add_term, session_id, term=body.term,
                    target=body.target, term_type=body.type,
                    context=body.context, note=body.note, by=user)

    @app.get("/pe/segments/{segment_id}", response_model=SegmentOut,
             dependencies=[Depends(require_user)])
    def get_segment(segment_id: int):
        return call(store.segment, segment_id)

    @app.get("/pe/segments/{segment_id}/revisions",
             response_model=List[RevisionOut],
             dependencies=[Depends(require_user)])
    def segment_revisions(segment_id: int):
        return call(store.revisions, segment_id)

    @app.get("/pe/segments/{segment_id}/assist", response_model=AssistOut,
             dependencies=[Depends(require_user)])
    def segment_assist(segment_id: int,
                       user: Optional[str] = Depends(require_user)):
        """Glossary terms this segment is subject to and TM matches
        (sentence sessions), and QA of its current target."""
        segment, session, glossary, which, job = context(segment_id)
        terms = (pe_qa.segment_terms(
                    glossary, segment, segment["target"],
                    source_lang=session.get("source_lang") or "",
                    locale=session["locale"])
                 if session["kind"] == "sentence" else [])
        return AssistOut(terms=terms,
                         qa=run_qa(segment, session, glossary,
                                   segment["target"]),
                         tm=tm_matches(segment, session, job, glossary),
                         ai_budget=ai_budget(session["id"], user),
                         glossary=which or None)

    def segment_job(segment_id: int):
        segment = call(store.segment, segment_id)
        session = call(store.session, segment["session_id"])
        job = job_for(session)
        if job is None:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "a file session has no job to raise source "
                                "issues on")
        return segment, session, job

    @app.get("/pe/segments/{segment_id}/source-issues",
             dependencies=[Depends(require_user)])
    def segment_source_issues(segment_id: int) -> list:
        """The source issues on this segment's string (or, in glossary
        post-editing, on its term): all a contractor sees of them."""
        segment, _session, job = segment_job(segment_id)
        return source_issues.for_uids(job, [segment["uid"]]).get(
            segment["uid"], [])

    @app.post("/pe/segments/{segment_id}/source-issues",
              status_code=status.HTTP_201_CREATED,
              dependencies=[Depends(require_user)])
    def raise_segment_source_issue(
            segment_id: int, body: SegmentIssueIn,
            user: Optional[str] = Depends(require_user)) -> dict:
        """Label a problem in this segment's source (or its glossary
        term). Contractors may: the segment is theirs (the tenant guard
        checks the assignment), the job's other queries are not."""
        segment, session, job = segment_job(segment_id)
        try:
            issue = source_issues.raise_issue(
                job, segment["uid"], category=body.category, note=body.note,
                suggested_fix=body.suggested_fix, locale=session["locale"],
                by=user)
        except source_issues.IssueError as err:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                str(err)) from None
        return {"id": issue["id"], "ref": issue["ref"],
                "issues": source_issues.for_uids(
                    job, [segment["uid"]]).get(segment["uid"], [])}

    def flag_target(segment_id: int):
        segment, session, job = segment_job(segment_id)
        if session["kind"] != "sentence":
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "glossary terms are flagged from sentence "
                                "post-editing; in a glossary session, edit "
                                "the term")
        return segment, session, job

    @app.get("/pe/segments/{segment_id}/glossary-flags",
             dependencies=[Depends(require_user)])
    def segment_glossary_flags(segment_id: int) -> list:
        """The glossary flags raised on this segment's string."""
        segment, session, job = flag_target(segment_id)
        return glossary_flags.for_uid(job, session["locale"], segment["uid"])

    @app.post("/pe/segments/{segment_id}/glossary-flags",
              status_code=status.HTTP_201_CREATED,
              dependencies=[Depends(require_user)])
    def flag_glossary_term(segment_id: int, body: GlossaryFlagIn,
                           user: Optional[str] = Depends(require_user)
                           ) -> dict:
        """Flag a glossary term seen in this string, to fix later in a
        glossary session: a wrong rendering, or a term the glossary lacks.
        Flagging the same term on the same string again updates it."""
        segment, session, job = flag_target(segment_id)
        terms, _which = pe_source.glossary_terms(job.store.job_dir,
                                                  session["locale"])
        string = {"uid": segment["uid"], "keys": segment.get("keys") or [],
                  # terms are in the original language, also in a pivot
                  "source": segment.get("original_source")
                  or segment["source"],
                  "target": segment["target"]}
        try:
            flag = glossary_flags.raise_flag(
                job, locale=session["locale"], term=body.term, by=user,
                string=string, glossary=terms or {},
                suggestion=body.suggestion, note=body.note)
        except glossary_flags.FlagError as err:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                str(err)) from None
        return {"flag": flag,
                "flags": glossary_flags.for_uid(job, session["locale"],
                                                segment["uid"])}

    @app.get("/jobs/{job_id}/glossary-flags",
             dependencies=[Depends(require_user)])
    def job_glossary_flags(locale: Optional[str] = None,
                           status_filter: Optional[str] = Query(
                               None, alias="status"),
                           job: Job = Depends(get_job)) -> list:
        """The job's glossary flags, each saying whether an open glossary
        session holds it (`in_session`)."""
        if status_filter and status_filter not in glossary_flags.STATUSES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"status is one of "
                                f"{', '.join(glossary_flags.STATUSES)}")
        return [{**f, "in_session": bool(
                    f["status"] == "open" and f.get("session_id")
                    and session_active(f["session_id"]))}
                for f in glossary_flags.load(job, locale=locale,
                                             status=status_filter)]

    @app.patch("/jobs/{job_id}/glossary-flags/{flag_id}",
               dependencies=[Depends(require_user)])
    def update_glossary_flag(flag_id: str, body: GlossaryFlagUpdate,
                             job: Job = Depends(get_job),
                             user: Optional[str] = Depends(require_user)
                             ) -> dict:
        """Dismiss a flag (nothing to fix), or open it again."""
        require_lead(user, "dismiss or reopen a glossary flag")
        try:
            return glossary_flags.update(job, flag_id, status=body.status,
                                         by=user)
        except KeyError:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                f"no glossary flag {flag_id}") from None
        except glossary_flags.FlagError as err:
            raise HTTPException(status.HTTP_409_CONFLICT, str(err)) from None

    @app.post("/pe/segments/{segment_id}/suggest", response_model=SuggestOut,
              dependencies=[Depends(require_user)])
    def segment_suggest(segment_id: int, body: SuggestIn,
                        user: Optional[str] = Depends(require_user)):
        """Up to three AI translations of this segment — only ever called
        by an editor's click. Each is QA-checked; none is applied. 429 once
        the session's or the user's daily token budget is spent; an
        identical request is answered from the cache for free."""
        instruction = body.instruction.strip()
        if len(instruction) > pe_ai.MAX_INSTRUCTION_CHARS:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"keep the request under "
                                f"{pe_ai.MAX_INSTRUCTION_CHARS} characters")
        segment, session, glossary, _, job = context(segment_id)
        if session["status"] != "open":
            raise HTTPException(status.HTTP_409_CONFLICT,
                                f"the session is {session['status']}")
        prompt = pe_ai.build_prompt(
            segment, source_lang=session.get("source_lang") or "",
            locale=session["locale"], pivot_lang=session.get("pivot_lang"),
            glossary=glossary if session["kind"] == "sentence" else None,
            style=style_of(job),
            neighbours=(call(store.neighbours, segment_id)
                        if session["kind"] == "sentence" else []),
            tm=tm_matches(segment, session, job, glossary),
            qa=run_qa(segment, session, glossary, segment["target"]),
            instruction=instruction,
            source_notes=(source_issues.client_notes(job).get(segment["uid"])
                          if job is not None else None))
        provider = ai_provider()
        model = f"{provider.name}/{provider.model}"
        key = pe_ai.cache_key(provider, prompt)

        def answer(raw, *, cached: bool, tokens: int) -> SuggestOut:
            return SuggestOut(
                suggestions=pe_ai.checked(
                    raw, segment, kind=session["kind"],
                    source_lang=session.get("source_lang") or "",
                    locale=session["locale"], glossary=glossary),
                model=model, cached=cached, tokens=tokens,
                budget=ai_budget(session["id"], user))

        hit = store.ai_cached(key)
        if hit is not None:
            store.ai_record(session_id=session["id"], segment_id=segment_id,
                            by=user, model=model, tokens=0, cached=True)
            return answer(hit, cached=True, tokens=0)
        budget = ai_budget(session["id"], user)
        if budget.session_used >= budget.session_limit:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                                "this session's AI budget is spent "
                                f"({budget.session_used:,} of "
                                f"{budget.session_limit:,} tokens)")
        if budget.user_used >= budget.user_limit:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                                "your AI budget for the last 24 hours is "
                                f"spent ({budget.user_used:,} of "
                                f"{budget.user_limit:,} tokens)")
        before = float(getattr(provider, "tokens_spent", 0.0) or 0.0)
        try:
            raw = pe_ai.ask(provider, prompt)
        except Exception as err:
            spent = int(float(getattr(provider, "tokens_spent", 0.0) or 0.0)
                        - before)
            store.ai_record(session_id=session["id"], segment_id=segment_id,
                            by=user, model=model, tokens=spent, cached=False)
            raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                                f"the model did not answer usefully: "
                                f"{str(err)[:300]}") from None
        tokens = int(float(getattr(provider, "tokens_spent", 0.0) or 0.0)
                     - before)
        store.ai_record(session_id=session["id"], segment_id=segment_id,
                        by=user, model=model, tokens=tokens, cached=False,
                        key=key, suggestions=raw)
        return answer(raw, cached=False, tokens=tokens)

    @app.put("/pe/segments/{segment_id}", response_model=SegmentOut,
             dependencies=[Depends(require_user)])
    def save_segment(segment_id: int, body: SaveIn,
                     user: Optional[str] = Depends(require_user)):
        """Saves run QA on the new target (stored with the segment and the
        revision). Confirming with a HIGH finding needs a note."""
        segment, session, glossary, _, _ = context(segment_id)
        qa = (run_qa(segment, session, glossary, body.target)
              if body.status != "removed" else [])
        return call(store.save, segment_id, lead=is_lead(user),
                    target=body.target,
                    status=body.status, base_version=body.base_version,
                    by=user, origin=body.origin,
                    origin_detail=body.origin_detail,
                    time_spent_ms=body.time_spent_ms, note=body.note,
                    resolution=body.resolution, qa=qa)

    @app.post("/pe/sessions/{session_id}/bulk-confirm",
              response_model=BulkConfirmOut,
              dependencies=[Depends(require_user)])
    def bulk_confirm(session_id: str, body: BulkConfirmIn,
                     user: Optional[str] = Depends(require_user),
                     principal=Depends(_caller)):
        """Preview (dry_run, the default) or confirm many segments at once.
        Segments with findings are skipped unless include_flagged; locked,
        someone else's, under review, empty or conflicted ones are always
        skipped and counted by reason."""
        session = call(store.session, session_id)
        if body.expect is not None:
            try:
                expect = {int(k): int(v) for k, v in body.expect.items()}
            except ValueError:
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                    "expect maps segment ids to versions")
            rows = call(store.matching, session_id,
                        segment_ids=list(expect), cap=BULK_MAX)
        else:
            if body.segment_ids is not None and not body.segment_ids:
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                    "choose at least one segment")
            expect = None
            rows = call(store.matching, session_id,
                        segment_ids=body.segment_ids,
                        statuses=body.statuses, query=(body.q or None),
                        has_findings=body.has_findings,
                        assignment_id=body.assignment,
                        priors=body.priors, cap=BULK_MAX)
        if principal.is_contractor:
            # Only the segments they edit: nothing unassigned, nobody
            # else's (the store skips the latter, not the former).
            edits = {a["id"] for a in store.work_of(principal.username)
                     if a["session_id"] == session_id
                     and a["assignee"].lower() == principal.username.lower()}
            rows = [r for r in rows if r.get("assignment_id") in edits]
        glossary = None
        job = job_for(session)
        if job is not None:
            glossary, _ = pe_qa.load_glossary(
                job.store.job_dir, session["locale"],
                _intake(job).get("game", ""))
        items = [{"id": r["id"],
                  "version": expect[r["id"]] if expect else r["version"],
                  "qa": (run_qa(r, session, glossary, r["target"])
                         if (r["target"] or "").strip() else [])}
                 for r in rows]
        scope = ({"segments": len(rows)} if body.segment_ids or expect
                 else {k: v for k, v in {
                     "statuses": body.statuses, "q": body.q,
                     "has_findings": body.has_findings or None,
                     "assignment": body.assignment,
                     "priors": body.priors}.items() if v})
        return call(store.bulk_confirm, session_id, items, by=user,
                    lead=is_lead(user),
                    include_flagged=body.include_flagged,
                    dry_run=body.dry_run, scope=scope, action=body.action)

    @app.post("/pe/sessions/{session_id}/source-issues",
              status_code=status.HTTP_201_CREATED,
              dependencies=[Depends(require_user)])
    def raise_selection_source_issue(
            session_id: str, body: SelectionIssueIn,
            user: Optional[str] = Depends(require_user),
            principal=Depends(_caller)) -> dict:
        """One dev query to the client on the chosen segments, or every one
        the filter shows (#176): their strings, or in glossary
        post-editing the chosen terms. A contractor's covers only the
        segments of their own assignments."""
        session = call(store.session, session_id)
        job = job_for(session)
        if job is None:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "a file session has no job to ask the "
                                "client about")
        if body.segment_ids is not None and not body.segment_ids:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "choose at least one segment")
        rows = call(store.matching, session_id, segment_ids=body.segment_ids,
                    statuses=body.statuses, query=(body.q or None),
                    has_findings=body.has_findings,
                    assignment_id=body.assignment, priors=body.priors,
                    cap=source_issues.MAX_TERM_INSTANCES)
        if principal.is_contractor:
            mine = set(_mine(store, principal, session_id))
            rows = [r for r in rows if r.get("assignment_id") in mine]
        if not rows:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "none of these segments is yours to raise "
                                "a query on" if principal.is_contractor
                                else "no segment matches")
        terms = [r["uid"][len("term:"):] for r in rows
                 if r["uid"].startswith("term:")]
        uids = [r["uid"] for r in rows if not r["uid"].startswith("term:")]
        try:
            query = source_issues.raise_query(
                job, category=body.category, question=body.question,
                title=body.title, handling=body.handling,
                priority=body.priority, suggested_fix=body.suggested_fix,
                uids=uids, terms=terms, locale=session["locale"], by=user)
        except source_issues.IssueError as err:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                str(err)) from None
        return {"id": query["id"], "ref": query["ref"],
                "strings": len(query["instances"]),
                "segments": len(rows),
                "issues": source_issues.for_uids(
                    job, [r["uid"] for r in rows])}

    @app.post("/pe/segments/{segment_id}/lock", response_model=SegmentOut,
              dependencies=[Depends(require_user)])
    def lock_segment(segment_id: int,
                     user: Optional[str] = Depends(require_user)):
        return call(store.lock, segment_id, by=user, lead=is_lead(user))

    @app.delete("/pe/segments/{segment_id}/lock", response_model=SegmentOut,
                dependencies=[Depends(require_user)])
    def unlock_segment(segment_id: int,
                       user: Optional[str] = Depends(require_user)):
        return call(store.unlock, segment_id, by=user)

    @app.post("/pe/sessions/{session_id}/submit", response_model=SessionOut,
              dependencies=[Depends(require_user)])
    def submit_session(session_id: str,
                       user: Optional[str] = Depends(require_user)):
        return call(store.submit, session_id, by=user)

    def job_is_running(job_id: str) -> bool:
        if job_id.startswith(FILE_JOB_PREFIX):
            return False
        runner = getattr(app.state, "runner", None)
        return bool(runner) and runner.state(job_id).status == "running"

    def open_review(job, session, terms: List[str], version, user):
        """D12: after G1 a glossary change sends the sentences that use the
        changed terms back to a person — as a new sentence session."""
        try:
            segments = pe_source.segments_using_terms(
                job.store.job_dir, session["locale"], terms, version=version)
        except pe_source.SourceError:
            segments = []
        if not segments:
            return {"affected": 0, "session_id": None}
        try:
            review = store.create_session(
                tenant_id=session["tenant_id"], job_id=session["job_id"],
                locale=session["locale"], source_lang=session["source_lang"],
                scope="glossary_review", segments=segments, by=user,
                title=f"Review after glossary v{version} · "
                      f"{session['locale']}")
            return {"affected": len(segments), "session_id": review["id"]}
        except Conflict as err:
            return {"affected": len(segments), "session_id": None,
                    "open_session": err.detail.get("session_id"),
                    "reason": "a sentence session is already open for "
                              "this language — review these strings there",
                    "uids": [s["uid"] for s in segments]}

    def write_back(session: dict, user: Optional[str]) -> dict:
        """Apply an approved session to its job (stage 6, D18). A
        standalone file session has no job: its result is the exported
        file, so there is nothing to write back."""
        job = job_for(session)
        if job is None:
            return session
        by = user or "anonymous"
        edits = call(store.decided, session["id"])
        if session["kind"] == "glossary":
            result = job.apply_glossary_edits(
                session["locale"], edits, by=by, session_id=session["id"])
            result["flags_resolved"] = glossary_flags.resolve(
                job, session["id"], edits,
                [s["term"] for s in result.get("skipped") or []], by=by)
            if result.get("where") == "frozen" and result["changed_terms"] \
                    and result.get("version"):
                result["review"] = open_review(
                    job, session, result["changed_terms"],
                    result["version"], user)
        else:
            result = job.apply_post_edits(
                session["locale"], edits, by=by, session_id=session["id"])
            if result.get("applied"):
                result["post_edit_lqa"] = start_post_edit_lqa(
                    job, session["locale"], user)
        return call(store.mark_written_back, session["id"], by=user,
                    result=result)

    def start_post_edit_lqa(job, locale: str, user: Optional[str]) -> str:
        """#85: post-edited text is reviewed by LQA as soon as it is
        written back, in the background, in the job's run slot. Returns
        what happened, for the session's write-back record. G3 stays
        blocked until a run covers it (Job.gate_blockers)."""
        runner = getattr(app.state, "runner", None)
        if runner is None:
            return "not started: no runner"
        from .. import lqa_rerun
        from ..controller import Job as _Job
        root, job_id = job.store.root, job.job_id
        # Jobs whose strings were never classified (before #38) get the
        # classifier first, so the review uses the right rubric.
        reclassify = job.unclassified_share() > 0.5

        def task(factory) -> dict:
            provider = factory(locale) if factory else None
            return lqa_rerun.rerun_lqa(
                _Job(root, job_id), locale, scope="post-edited",
                reclassify_first=reclassify, provider=provider,
                by=f"auto after post-editing ({user or 'anonymous'})")

        label = f"LQA after post-editing · {locale}" + (
            " · re-classify" if reclassify else "")
        try:
            runner.start_task(job_id, label, task)
        except ValueError as err:
            return f"not started: {err}"
        return "started"

    @app.post("/pe/sessions/{session_id}/approve", response_model=SessionOut,
              dependencies=[Depends(require_user)])
    def approve_session(session_id: str, body: NoteIn = NoteIn(),
                        user: Optional[str] = Depends(require_user)):
        """Approve and write the session back into its job: sentences →
        the job's results, the TM and G3 verdicts (re-emitting delivered
        files); glossary → the staged glossary before G1, a new frozen
        version after it (plus a review session for affected sentences).
        Refused (409) while the pipeline is running this job."""
        require_lead(user, "approve a session")
        session = call(store.session, session_id)
        if job_is_running(session["job_id"]):
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "the pipeline is running this job — approve "
                                "when it pauses at a gate")
        approved = call(store.approve, session_id, by=user, note=body.note)
        try:
            return write_back(approved, user)
        except HTTPException:
            raise
        except Exception as err:                     # noqa: BLE001
            return {**approved, "write_back_error": str(err)[:500]}

    @app.post("/pe/sessions/{session_id}/write-back",
              response_model=SessionOut,
              dependencies=[Depends(require_user)])
    def write_back_session(session_id: str,
                           user: Optional[str] = Depends(require_user)):
        """Retry writing an approved session back. Idempotent: strings
        already applied are reported as unchanged."""
        session = call(store.session, session_id)
        if session["status"] != "approved":
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "only an approved session can be written back")
        if job_is_running(session["job_id"]):
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "the pipeline is running this job — retry "
                                "when it pauses at a gate")
        try:
            return write_back(session, user)
        except ValueError as err:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(err)) from None

    @app.post("/pe/sessions/{session_id}/send-back",
              response_model=SessionOut,
              dependencies=[Depends(require_user)])
    def send_back_session(session_id: str, body: NoteIn,
                          user: Optional[str] = Depends(require_user)):
        require_lead(user, "send a session back")
        return call(store.send_back, session_id, by=user,
                    note=body.note or "")

    @app.delete("/pe/sessions/{session_id}",
                dependencies=[Depends(require_user)])
    def delete_session(session_id: str,
                       user: Optional[str] = Depends(require_user)) -> dict:
        """Delete one session into its organization's trash (lead-only),
        where a lead can restore it or delete it for good. Whatever an
        approved session already wrote into its job stays there; one
        approved but not yet written back is refused — retry the
        write-back first, or its edits would never reach the job."""
        from .. import trash
        require_lead(user, "delete a post-editing session")
        session = call(store.session, session_id)
        if session["status"] == "approved" and not session.get(
                "written_back_at") and not session["job_id"].startswith(
                    FILE_JOB_PREFIX):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "this session is approved but not written back into its "
                "job yet; retry the write-back first")
        tenant = session.get("tenant_id") or "default"
        standalone = session["job_id"].startswith(FILE_JOB_PREFIX)
        game = None
        if not standalone:
            try:
                game = _intake(job_for(session)).get("game")
            except HTTPException:
                game = None                     # its job is gone already
        progress = session.get("progress") or {}
        about = {"tenant_id": tenant, "game": game,
                 "title": session.get("title"), "locale": session["locale"],
                 "session_kind": session.get("kind") or "sentence",
                 "status": session["status"],
                 "segment_count": session.get("segment_count"),
                 "decided": sum(progress.get(k, 0) for k in
                                ("confirmed", "rejected", "removed")),
                 "standalone": standalone}
        root = app.state.tenant_roots.root_for(tenant)
        try:
            manifest = trash.trash_session(root, session_id, store=store,
                                           by=user, about=about)
        except (NotFound, Conflict) as err:
            raise _http(err) from None
        return {"trash_id": manifest["id"], "session_id": session_id,
                "job_id": session["job_id"]}

    _register_files(app, get_job, require_user, store, job_for, call, run_qa)
    _register_team(app, require_user, store, call, require_lead)


def _register_files(app, get_job, require_user, store: PEStore, job_for,
                    call, run_qa) -> None:
    """Stage 6 files: export, vendor round trip, standalone sessions."""
    root = store.path.parent

    def exports_dir(session_id: str) -> Path:
        return root / "exports" / session_id

    async def save_upload(upload: UploadFile, folder: Path) -> Path:
        name = safe_filename_part(Path(upload.filename or "").name,
                                  fallback="upload")
        if Path(name).suffix.lower() not in pe_files.IMPORT_SUFFIXES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"upload an {', '.join(pe_files.IMPORT_SUFFIXES)}"
                                f" file")
        data = await upload.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                                "the file is larger than 20 MB")
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = folder / f"{stamp}-{name}"
        path.write_bytes(data)
        limits.check_archive(path)
        return path

    def all_segments(session_id: str) -> List[dict]:
        out, offset = [], 0
        while True:
            page = call(store.segments, session_id, order="file",
                        offset=offset, limit=500)
            out += page["items"]
            offset += len(page["items"])
            if offset >= page["total"] or not page["items"]:
                return out

    def file_name(session: dict, job, suffix: str) -> str:
        game = (_intake(job).get("game") if job is not None else None) \
            or session.get("title") or "session"
        slug = safe_filename_part(str(game).replace(" ", ""), fallback="session")
        return f"{slug}_mtpe_{session['locale']}_{session['id'][:8]}{suffix}"

    def publish(session: dict, job, paths: List[Path]) -> List[ExportedFile]:
        """Every export is downloadable from the session; a job session's
        is also copied to the project's 30-deliverables and listed in the
        job's Files (the outputs manifest)."""
        import shutil

        from .. import outputs
        out = []
        for path in paths:
            listed = None
            if job is not None:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
                folder = (job.store.root.resolve().parent / "30-deliverables"
                          / f"{stamp}-pe-export")
                if "-po-delivery" in str(path):
                    listed = path                     # already delivered there
                else:
                    folder.mkdir(parents=True, exist_ok=True)
                    listed = folder / path.name
                    shutil.copyfile(path, listed)
                outputs.record_outputs(job.store.job_dir, [listed],
                                       tool="pe_export",
                                       locale=session["locale"])
            out.append(ExportedFile(
                name=path.name,
                download=f"/pe/sessions/{session['id']}/download?name={path.name}",
                path=str(listed) if listed else None))
        return out

    @app.post("/pe/sessions/{session_id}/export", response_model=ExportOut,
              dependencies=[Depends(require_user)])
    def export_session(session_id: str, body: ExportIn = ExportIn()):
        """Write the session to a file: `xlsx` — the MTPE PE form (with
        Orbit8_ID / Orbit8_Version so it can be imported back exactly),
        `jsonl` — bilingual records, `po` — the job's .po sources patched
        with the CONFIRMED strings (po_patch.deliver_from_review)."""
        if body.format not in pe_files.FORMATS:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"format must be one of "
                                f"{', '.join(pe_files.FORMATS)}")
        session = call(store.session, session_id)
        job = job_for(session)
        segments = all_segments(session_id)
        folder = exports_dir(session_id)
        folder.mkdir(parents=True, exist_ok=True)
        if body.format == "xlsx":
            path = pe_files.export_xlsx(segments, folder / file_name(
                session, job, ".xlsx"), session_id=session_id,
                kind=session.get("kind") or "sentence")
            return ExportOut(files=publish(session, job, [path]))
        if body.format == "jsonl":
            path = pe_files.export_jsonl(
                segments, folder / file_name(session, job, ".jsonl"),
                source_lang=session.get("source_lang") or "",
                locale=session["locale"], session_id=session_id,
                kind=session.get("kind") or "sentence")
            return ExportOut(files=publish(session, job, [path]))
        # po delivery
        from ..po_patch import deliver_from_review
        if job is not None:
            po_files = [Path(p) for p in job.control.get("source_files", [])
                        if str(p).lower().endswith(".po")]
            out_dir = job.store.root.resolve().parent / "30-deliverables"
        else:
            po_files = sorted((root / "files" / session_id).glob("*.po"))
            out_dir = folder
        if not po_files:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "there is no .po source to deliver into")
        if not any(s["status"] == "confirmed" for s in segments):
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "nothing is confirmed yet")
        review = pe_files.delivery_review(segments, folder / file_name(
            session, job, "_delivery_review.xlsx"))
        report = deliver_from_review(review, po_files, out_dir,
                                     locale=session["locale"])
        import shutil
        delivered = []
        for produced in report.outputs:
            produced = Path(produced)
            copy = folder / produced.name
            if produced.resolve() != copy.resolve():
                shutil.copyfile(produced, copy)
            delivered.append(copy)
        files = publish(session, None, delivered)
        if job is not None:
            from .. import outputs
            outputs.record_outputs(job.store.job_dir,
                                   [Path(p) for p in report.outputs],
                                   tool="deliver_po", locale=session["locale"])
        return ExportOut(files=files, report=report.counts()
                         | {"blocked": report.blocked,
                            "delivery_dir": str(report.delivery_dir)})

    @app.get("/pe/sessions/{session_id}/download",
             dependencies=[Depends(require_user)])
    def download_export(session_id: str, name: str):
        call(store.session, session_id)
        folder = exports_dir(session_id).resolve()
        path = (folder / name).resolve()
        if path.parent != folder or not path.is_file():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such export")
        return FileResponse(path, filename=path.name)

    @app.post("/pe/sessions/{session_id}/import",
              dependencies=[Depends(require_user)])
    async def import_into_session(session_id: str,
                                  file: UploadFile = File(...),
                                  user: Optional[str] = Depends(require_user)
                                  ) -> dict:
        """The vendor round trip: a filled PE form (or jsonl / .po) becomes
        revisions with origin `import`, attributed to the importer. Rows
        are matched by Orbit8_ID, game key, or unique source; a string
        changed in Orbit8 since the export is a conflict, not an
        overwrite; a confirmation QA refuses is kept as a draft."""
        session = call(store.session, session_id)
        if session["status"] != "open":
            raise HTTPException(status.HTTP_409_CONFLICT,
                                f"the session is {session['status']}")
        saved = await save_upload(file, root / "imports" / session_id)
        try:
            rows = pe_files.read_any(saved)
        except pe_files.FileError as err:
            raise HTTPException(422,
                                str(err)) from None
        segments = all_segments(session_id)
        glossary = None
        job = job_for(session)
        if job is not None:
            from ..pe import qa as pe_qa_mod
            glossary, _ = pe_qa_mod.load_glossary(
                job.store.job_dir, session["locale"],
                _intake(job).get("game", ""))

        def save(seg, *, target, status, note, origin_detail,
                 resolution=None):
            qa = run_qa(seg, session, glossary, target)
            saved = store.save(seg["id"], lead=is_lead(user), target=target,
                               status=status,
                               base_version=seg["version"], by=user,
                               origin="import", origin_detail=origin_detail,
                               note=note, resolution=resolution, qa=qa)
            seg["version"] = saved["version"]    # a fallback save follows
            return saved

        def add_term(row):
            """A term an editor added in the session the file came from."""
            return store.add_term(session_id, term=row.source,
                                  target=row.target,
                                  term_type=row.term_type or "other",
                                  note=row.note, by=user)

        kind = session.get("kind") or "sentence"
        result = pe_files.apply_rows(rows, segments, save=save,
                                     filename=Path(file.filename or "").name,
                                     session_id=session_id, kind=kind,
                                     add_term=add_term if kind == "glossary"
                                     else None)
        result["rows"] = len(rows)
        return result

    @app.post("/pe/sessions/import", status_code=status.HTTP_201_CREATED,
              dependencies=[Depends(require_user)])
    async def session_from_file(file: UploadFile = File(...),
                                locale: str = Form(...),
                                source_lang: str = Form(""),
                                title: str = Form(""),
                                user: Optional[str] = Depends(require_user),
                                principal=Depends(_caller)) -> dict:
        """A standalone session from a PE form, .po or bilingual jsonl —
        no job behind it: no glossary, no job TM, no write-back. Export
        it when done."""
        if not is_locale(locale):
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"{locale!r} is not a language code")
        import tempfile
        import uuid
        with tempfile.TemporaryDirectory() as tmp:
            saved = await save_upload(file, Path(tmp))
            try:
                segments = pe_files.segments_from_file(saved)
            except pe_files.FileError as err:
                raise HTTPException(422,
                                    str(err)) from None
            name = Path(file.filename or "file").name
            session = call(
                store.create_session, tenant_id=principal.tenant_id,
                job_id=f"{FILE_JOB_PREFIX}{uuid.uuid4().hex[:12]}",
                locale=locale, source_lang=source_lang or None, scope="file",
                segments=segments, by=user, title=title or name)
            keep = root / "files" / session["id"]
            keep.mkdir(parents=True, exist_ok=True)
            (keep / safe_filename_part(name, fallback="upload")).write_bytes(
                saved.read_bytes())
        return session

    @app.get("/pe/sessions", dependencies=[Depends(require_user)])
    def list_file_sessions(kind: str = "file",
                           principal=Depends(_caller)) -> List[dict]:
        """The caller's organization's standalone file sessions (job
        sessions are listed per job)."""
        if kind != "file":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "kind=file only")
        return [s for s in store.file_sessions(FILE_JOB_PREFIX)
                if principal.can_see(s.get("tenant_id"))]

    @app.get("/pe/my-work", dependencies=[Depends(require_user)])
    def my_work(principal=Depends(_caller)) -> List[dict]:
        """Every assignment the caller edits or reviews, with its session —
        the home page of a contractor account."""
        if principal.username is None:
            return []
        out, sessions = [], {}
        for a in store.work_of(principal.username):
            sid = a["session_id"]
            if sid not in sessions:
                sessions[sid] = _for_caller(call(store.session, sid),
                                            principal)
            role = ("assignee" if a["assignee"].lower()
                    == principal.username.lower() else "reviewer")
            out.append({"assignment": a, "role": role,
                        "session": sessions[sid]})
        return out


def _register_team(app, require_user, store: PEStore, call,
                   require_lead) -> None:
    """Stage 7: assignments, the review step, people and activity."""
    import csv
    import io

    from fastapi.responses import Response

    def all_segments(session_id: str) -> List[dict]:
        out, offset = [], 0
        while True:
            page = call(store.segments, session_id, order="file",
                        offset=offset, limit=500)
            out += page["items"]
            offset += len(page["items"])
            if offset >= page["total"] or not page["items"]:
                return out

    def plan(session_id: str, mode: str, *, parts: int = 0,
             ranges: Optional[List[List[int]]] = None):
        """(names, groups of segment ids) for a split."""
        if mode not in pe_assign.MODES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"mode must be one of "
                                f"{', '.join(pe_assign.MODES)}")
        segments = all_segments(session_id)
        try:
            if mode == "count":
                groups = pe_assign.by_count(segments, parts)
                names = [f"Part {i}" for i in range(1, len(groups) + 1)]
            elif mode == "range":
                groups = pe_assign.by_range(
                    segments, [tuple(r[:2]) for r in ranges or []
                               if len(r) >= 2])
                names = [f"Rows {r[0]}–{r[1]}" for r in ranges or []]
            else:
                names, groups = pe_assign.by_type(segments)
        except pe_assign.SplitError as err:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(err)) from None
        return names, groups, {s["id"]: s["seq"] + 1 for s in segments}

    @app.get("/pe/people", dependencies=[Depends(require_user)])
    def people(session_id: Optional[str] = None,
               user: Optional[str] = Depends(require_user),
               principal=Depends(_caller)) -> dict:
        """Who can be assigned, who the leads are, and whether the caller
        is one. With `session_id`, for that session: its organization's
        people, plus Orbit8 staff and contractors when the caller is the
        operator (`contractors` lists which). A contractor sees only
        themselves."""
        if principal.is_contractor:
            return {"users": [user], "leads": [], "contractors": [user],
                    "me": user, "lead": False, "everyone_is_lead": False}
        owner = principal.tenant_id
        if session_id:
            session = call(store.session, session_id)
            if not principal.can_see(session.get("tenant_id")):
                raise HTTPException(status.HTTP_404_NOT_FOUND,
                                    f"no post-editing session {session_id}")
            owner = session.get("tenant_id") or owner
        pool = assignable(app, principal, owner) or {}
        known = sorted(pool)
        lead_names = sorted(n for n in pool if is_lead(n))
        return {"users": known, "leads": lead_names,
                "contractors": sorted(n for n, k in pool.items()
                                      if k == "contractor"),
                "me": user, "lead": is_lead(user),
                "everyone_is_lead": bool(known) and lead_names == known}

    def check_people(session_id: str, principal, *names: Optional[str]):
        """Refuse an assignee or reviewer the caller may not assign: an
        unknown name, another client's people, or (for a client) a
        contractor — Orbit8 decides who works on a client's project."""
        session = call(store.session, session_id)
        pool = assignable(app, principal,
                          session.get("tenant_id") or principal.tenant_id)
        if pool is None:
            return
        bad = sorted({n for n in names if n and n.strip()
                      and n.strip() not in pool})
        if bad:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"cannot assign {', '.join(bad)}: not "
                                f"someone you can assign in this session")

    def session_of(assignment_id: int) -> str:
        return call(store.assignment, assignment_id)["session_id"]

    @app.get("/pe/sessions/{session_id}/assignments",
             dependencies=[Depends(require_user)])
    def list_assignments(session_id: str,
                         principal=Depends(_caller)) -> List[dict]:
        rows = call(store.assignments, session_id)
        if principal.is_contractor:
            mine = set(_mine(store, principal, session_id))
            rows = [a for a in rows if a["id"] in mine]
        return rows

    @app.post("/pe/sessions/{session_id}/assignments/preview",
              dependencies=[Depends(require_user)])
    def preview_assignments(session_id: str, body: PreviewIn
                            ) -> List[PreviewPart]:
        names, groups, rows = plan(session_id, body.mode, parts=body.parts,
                                   ranges=body.ranges)
        return [PreviewPart(name=n, size=len(g),
                            rows=[min(rows[i] for i in g),
                                  max(rows[i] for i in g)])
                for n, g in zip(names, groups)]

    @app.post("/pe/sessions/{session_id}/assignments",
              dependencies=[Depends(require_user)])
    def create_assignments(session_id: str, body: AssignIn,
                           user: Optional[str] = Depends(require_user),
                           principal=Depends(_caller)) -> List[dict]:
        """Split the session and assign the parts (lead). Replaces any
        earlier split, as long as nothing is under review or accepted."""
        require_lead(user, "split and assign a session")
        check_people(session_id, principal,
                     *[p.assignee for p in body.assignments],
                     *[p.reviewer for p in body.assignments])
        names, groups, _ = plan(session_id, body.mode,
                                parts=len(body.assignments),
                                ranges=body.ranges)
        if len(body.assignments) != len(groups):
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"this split makes {len(groups)} part(s); "
                                f"give one assignee for each")
        return call(store.create_assignments, session_id, [
            {"name": part.name or name, "assignee": part.assignee,
             "reviewer": part.reviewer, "segment_ids": ids}
            for part, name, ids in zip(body.assignments, names, groups)],
            by=user)

    @app.delete("/pe/sessions/{session_id}/assignments",
                status_code=status.HTTP_204_NO_CONTENT,
                dependencies=[Depends(require_user)])
    def clear_assignments(session_id: str,
                          user: Optional[str] = Depends(require_user)):
        require_lead(user, "remove assignments")
        call(store.clear_assignments, session_id, by=user)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.patch("/pe/assignments/{assignment_id}",
               dependencies=[Depends(require_user)])
    def update_assignment(assignment_id: int, body: AssignmentUpdate,
                          user: Optional[str] = Depends(require_user),
                          principal=Depends(_caller)) -> dict:
        require_lead(user, "reassign")
        check_people(session_of(assignment_id), principal,
                     body.assignee, body.reviewer)
        return call(store.update_assignment, assignment_id, by=user,
                    assignee=body.assignee, reviewer=body.reviewer,
                    name=body.name)

    @app.post("/pe/assignments/{assignment_id}/submit",
              dependencies=[Depends(require_user)])
    def submit_assignment(assignment_id: int,
                          user: Optional[str] = Depends(require_user)) -> dict:
        return call(store.submit_assignment, assignment_id, by=user,
                    lead=is_lead(user))

    @app.post("/pe/segments/{segment_id}/review", response_model=SegmentOut,
              dependencies=[Depends(require_user)])
    def review_segment(segment_id: int, body: ReviewIn,
                       user: Optional[str] = Depends(require_user)):
        return call(store.review_segment, segment_id, verdict=body.verdict,
                    note=body.note, by=user, lead=is_lead(user))

    @app.post("/pe/assignments/{assignment_id}/finish-review",
              dependencies=[Depends(require_user)])
    def finish_review(assignment_id: int, body: FinishReviewIn = FinishReviewIn(),
                      user: Optional[str] = Depends(require_user)) -> dict:
        return call(store.finish_review, assignment_id, by=user,
                    lead=is_lead(user), accept_rest=body.accept_rest)

    @app.get("/pe/sessions/{session_id}/activity",
             dependencies=[Depends(require_user)])
    def activity(session_id: str, by: Optional[str] = None, offset: int = 0,
                 limit: int = 200) -> dict:
        return call(store.activity, session_id, by=by, offset=offset,
                    limit=limit)

    @app.get("/pe/sessions/{session_id}/activity.csv",
             dependencies=[Depends(require_user)])
    def activity_csv(session_id: str, by: Optional[str] = None):
        data = call(store.activity, session_id, by=by, limit=1_000_000)
        buf = io.StringIO()
        cols = ["at", "by", "kind", "row", "uid", "status", "verdict",
                "event", "origin", "previous", "target", "edit_distance",
                "edit_from_mt", "time_spent_ms", "note"]
        writer = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        writer.writeheader()
        for item in data["items"]:
            writer.writerow({k: item.get(k) for k in cols})
        return Response(
            "\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition":
                     f'attachment; filename="pe-activity-{session_id[:8]}.csv"'})


def _intake(job: Job) -> dict:
    """The intake payload, or {} — read straight from the artifact so this
    module needs nothing from the stage machinery."""
    import json
    path = job.store.job_dir / "s0" / "intake.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))["payload"]
    except (OSError, ValueError, KeyError):
        return {}
