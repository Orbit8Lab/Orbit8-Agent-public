"""Job actions: one definition behind both the web's buttons and the chat (#94).

The chat could not re-classify a job, re-run its LQA, fix a gap, relabel
strings or undo a sign-off, although the web could do all of these. Asked
"can you re-classify all source text using AI", it found the only tool
mentioning classification (`analyze`, which works on files) and asked for
files. The model reasoned correctly from what it was given; it was given
the wrong set of tools, and nothing kept the two surfaces in step.

Each `JobAction` here declares, once: what it does (for the chat's tool
list), the words people use for it (English and Chinese), its arguments,
whether it is a lead's action, whether it asks for confirmation, how to
describe a concrete call with its scope and cost ("Re-classify 539
strings with AI · about 14 AI calls"), its HTTP route, and how to run it.
The HTTP endpoints and the chat tools both call `run`, so they cannot
drift apart; `tests/test_actions.py` fails if they do.

Background actions (anything calling the AI on many strings) run through
the job runner's `start_task` with live progress (#89); the chat replies
that it started and where to watch, instead of blocking for minutes.
"""
from __future__ import annotations

import json
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import gaps as gp
from . import lqa_rerun
from . import source_analysis as sa


class ActionError(ValueError):
    """Refused, with an HTTP-like status: 403 not allowed, 409 conflict,
    422 bad arguments."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class ActionContext:
    """What running an action needs from its surface (web or chat)."""
    by: Optional[str] = None
    is_lead: bool = True
    #: start_task(label, task) -> None: background run with progress.
    #: None (CLI, tests): run the task here, synchronously.
    start_task: Optional[Callable[[str, Callable], Any]] = None
    #: provider factory for synchronous runs (locale -> provider)
    factory: Optional[Callable[[Optional[str]], Any]] = None
    #: resume the pipeline (untranslated strings)
    start_pipeline: Optional[Callable[[], Any]] = None
    #: the post-editing store (opening a PE session for a gap)
    pe_store: Any = None
    #: is the job's run slot busy?
    running: bool = False


@dataclass
class JobAction:
    name: str
    summary: str
    args_doc: str
    synonyms: Tuple[str, ...]
    http: str
    lead_only: bool
    confirm: bool
    background: bool
    describe: Callable[[Any, dict], str]
    run: Callable[[Any, dict, ActionContext], dict]
    extra: Dict[str, Any] = field(default_factory=dict)


def _ceil(n: int, size: int) -> int:
    return -(-n // size)


def _locale(job, args: dict) -> str:
    locales = job._intake().target_locales
    locale = args.get("locale") or (locales[0] if len(locales) == 1 else None)
    if not locale:
        raise ActionError(422, f"which language? one of {', '.join(locales)}")
    if locale not in locales:
        raise ActionError(422, f"{locale!r} is not a target language "
                               f"({', '.join(locales)})")
    return locale


def _background(ctx: ActionContext, label: str, task: Callable) -> dict:
    if ctx.running:
        raise ActionError(409, "the job is running; wait for it to stop")
    if ctx.start_task is None:                 # CLI / tests: run here
        result = task(ctx.factory)
        return {"status": "done", "label": label, "result": result}
    try:
        ctx.start_task(label, task)
    except ValueError as err:
        raise ActionError(409, str(err)) from None
    return {"status": "running", "label": label,
            "where": "progress shows on the job page"}


# ------------------------------------------------- existing translations

def _existing_check(job, args: dict) -> str:
    from . import existing_translations as et
    try:
        return et.validate(job, str(args.get("use") or ""), args.get("locale"))
    except ValueError as err:
        raise ActionError(409, str(err)) from None


def _existing_describe(job, args: dict) -> str:
    from . import existing_translations as et
    locale = _existing_check(job, args)
    count = sum(d["count"] for d in et.summary(job))
    if args.get("use") == "review":
        return (f"Use the {count} translations the source files already hold "
                f"as this job's {locale} translations: the AI translates only "
                f"the empty or fuzzy entries, and LQA checks all of them.")
    return (f"Ignore the {count} existing {locale} translations: every string "
            f"is translated fresh.")


def _existing_run(job, args: dict, ctx: ActionContext) -> dict:
    from . import existing_translations as et
    _existing_check(job, args)
    record = et.save(job, str(args["use"]), args.get("locale"), by=ctx.by)
    return {"status": "done", **record}


# ------------------------------------------------------ intake scripts

def _script_file(job, args: dict) -> Path:
    """The source file an intake-script action is about: `file` as the
    Sources page lists it, or the only file that needs a script."""
    from .source_formats import SUPPORTED
    if job.store.exists(1, "strings"):
        raise ActionError(409, "the sources were already ingested")
    paths = [Path(p) for p in job.control.get("source_files", [])]
    unread = [p for p in paths if p.suffix.lower() not in SUPPORTED]
    name = str(args.get("file") or "").strip()
    if name:
        match = [p for p in paths if p.name == name
                 or p.as_posix().endswith("/" + name)]
        if not match:
            raise ActionError(404, f"{name!r} is not a source file of this job")
        if match[0] not in unread:
            raise ActionError(409, f"{match[0].name} has a built-in reader; "
                                   f"it needs no intake script")
        return match[0]
    if len(unread) == 1:
        return unread[0]
    if not unread:
        raise ActionError(409, "every source file has a built-in reader")
    raise ActionError(422, "which file? one of " + ", ".join(
        p.name for p in unread))


def _script_write_describe(job, args: dict) -> str:
    path = _script_file(job, args)
    correction = str(args.get("correction") or "").strip()
    if correction:
        return (f"Revise the intake script for {path.name} so that: "
                f"{correction}. About 1–3 AI calls; you check what it reads "
                f"again before it is used.")
    return (f"Let the AI write a script that reads {path.name}. About 1–3 AI "
            f"calls; you check what it reads before it is used.")


def _script_write_run(job, args: dict, ctx: ActionContext) -> dict:
    from . import intake_review as ir
    path = _script_file(job, args)
    correction = str(args.get("correction") or "").strip() or None
    if correction and ir.record(job, path) is None:
        raise ActionError(409, f"{path.name} has no intake script to correct "
                               f"yet; read it with AI first")
    root, job_id = job.store.root, job.job_id
    instruction = str(args.get("instruction") or "").strip() or None

    def task(factory):
        from .controller import Job
        provider = factory(None) if factory else None
        if provider is None:
            raise ValueError("writing an intake script needs a model; this "
                             "agent runs without one (dry run)")
        return ir.write(Job(root, job_id), path, provider, by=ctx.by,
                        correction=correction, instruction=instruction)

    verb = "Revise" if correction else "Write"
    return _background(ctx, f"{verb} the intake script for {path.name}", task)


def _script_confirm_describe(job, args: dict) -> str:
    from . import intake_review as ir
    path = _script_file(job, args)
    rec = ir.record(job, path)
    if rec is None:
        raise ActionError(409, f"{path.name} has no intake script yet; read "
                               f"it with AI first")
    return (f"Confirm that the script for {path.name} reads it correctly "
            f"({rec.record_count} strings). Ingest will use it, and it is "
            f"saved for this client: the next file with the same layout is "
            f"read without AI.")


def _script_confirm_run(job, args: dict, ctx: ActionContext) -> dict:
    from . import intake_review as ir
    path = _script_file(job, args)
    try:
        return {"status": "done", **ir.confirm(job, path, by=ctx.by)}
    except ir.ReviewError as err:
        raise ActionError(409, str(err)) from None


# ------------------------------------- earlier translations as TM (#142)

_TRUST_WORDS = {"locked": "Locked (used as final, no post-editing)",
                "reuse": "Reuse + LQA", "post_edit": "Post-edit (a person "
                "confirms each reused string)", "reference": "Reference only",
                None: "the agent's recommendation"}


def _ref_name(job, args: dict, kinds=("tm", "glossary")) -> str:
    """The reference name ("<kind>/<file>") of a TM or glossary file named
    by its file; the kind prefix is needed only when both kinds have it."""
    raw = str(args.get("file") or "").strip()
    if not raw:
        raise ActionError(422, "which file?")
    names = {e["name"]: e for e in job.references().entries()}
    if raw.split("/", 1)[0] in kinds and raw in names:
        return raw
    found = [f"{k}/{raw}" for k in kinds if f"{k}/{raw}" in names]
    if len(found) == 1:
        return found[0]
    if not found:
        raise ActionError(404, f"{raw!r} is not a "
                               + " or ".join(_KIND_WORDS[k] for k in kinds)
                               + " file of this job")
    raise ActionError(422, f"{raw} is both a TM and a glossary file; say "
                           f"which, e.g. glossary/{raw}")


_KIND_WORDS = {"tm": "translation memory", "glossary": "glossary"}


def _tm_name(job, args: dict) -> str:
    return _ref_name(job, args, ("tm",))


def _tm_set_describe(job, args: dict) -> str:
    name = _tm_name(job, args)
    parts = []
    if "trust" in args:
        parts.append(f"use it as {_TRUST_WORDS.get(args['trust'], args['trust'])}")
    if args.get("lang"):
        parts.append(f"read it as {args['lang']}")
    if args.get("partner"):
        parts.append(f"pair it with {args['partner']}")
    return (f"For {name.split('/', 1)[1]}: " + "; ".join(parts or ["no change"])
            + ". It applies to strings not translated yet.")


def _tm_set_run(job, args: dict, ctx: ActionContext) -> dict:
    from . import tm_files
    name = _tm_name(job, args)
    try:
        if "trust" in args:
            tm_files.set_trust(job, name, args.get("trust") or None,
                               by=ctx.by, is_lead=ctx.is_lead)
        if args.get("lang") or args.get("partner"):
            partner = args.get("partner")
            tm_files.set_side(job, name, lang=args.get("lang"),
                              partner=(partner if not partner or
                                       partner.startswith("tm/")
                                       else f"tm/{partner}"))
    except PermissionError as err:
        raise ActionError(403, str(err)) from None
    except tm_files.TMError as err:
        raise ActionError(422, str(err)) from None
    return {"status": "done", "file": name.split("/", 1)[1],
            **{k: args[k] for k in ("trust", "lang", "partner") if k in args}}


def _tm_read_describe(job, args: dict) -> str:
    name = _ref_name(job, args).split("/", 1)[1]
    verb = "Revise how the AI reads" if args.get("correction") else "Let the AI read"
    return (f"{verb} {name}: it writes a script in the sandbox and checks "
            f"what it reads (pairs, languages, placeholders). A few AI calls; "
            f"nothing is reused until a person confirms the result.")


def _tm_read_run(job, args: dict, ctx: ActionContext) -> dict:
    from . import reference_reading as rr
    name = _ref_name(job, args)
    kind = name.split("/", 1)[0]
    root, job_id = job.store.root, job.job_id
    instruction = str(args.get("instruction") or "").strip() or None
    correction = str(args.get("correction") or "").strip() or None

    def task(factory):
        from .controller import Job
        provider = factory(None) if factory else None
        if provider is None:
            raise ValueError("reading a file with AI needs a model; this "
                             "agent runs without one (dry run)")
        return rr.write_script(Job(root, job_id), name, provider, kind=kind,
                               by=ctx.by, instruction=instruction,
                               correction=correction)

    return _background(ctx, f"Read {name.split('/', 1)[1]} with AI", task)


def _tm_confirm_describe(job, args: dict) -> str:
    name = _ref_name(job, args)
    script = job.references().get(name).get("script")
    if not script:
        raise ActionError(409, f"{name.split('/', 1)[1]} has no AI reading to "
                               f"confirm yet")
    return (f"Confirm that the AI read {name.split('/', 1)[1]} correctly "
            f"({script['count']} pairs). The file is then used, and the "
            f"script is saved for this client.")


def _tm_confirm_run(job, args: dict, ctx: ActionContext) -> dict:
    from . import reference_reading as rr
    name = _ref_name(job, args)
    try:
        return {"status": "done", **rr.confirm_script(
            job, name, by=ctx.by, kind=name.split("/", 1)[0])}
    except rr.ReadError as err:
        raise ActionError(409, str(err)) from None


# ------------------------------------------ client glossary files (#143)

def _glossary_set_describe(job, args: dict) -> str:
    name = _ref_name(job, args, ("glossary",)).split("/", 1)[1]
    parts = []
    if args.get("trust") == "preferred":
        parts.append("use its terms as suggestions, approved at G1")
    elif args.get("trust") == "locked":
        parts.append("lock its terms (enforced on every string)")
    elif args.get("trust") == "dnt":
        parts.append("keep every term in it as written, untranslated")
    elif args.get("trust") == "forbidden":
        parts.append("forbid its renderings: a translation using one is a "
                     "terminology defect")
    if args.get("ignored") is True:
        parts.append("ignore it: its terms leave the glossary and G1 no "
                     "longer waits for it")
    elif args.get("ignored") is False:
        parts.append("use it again")
    if args.get("lang"):
        parts.append(f"read it as {args['lang']}")
    if args.get("partner"):
        parts.append(f"pair it with {args['partner']}")
    return f"For the glossary {name}: " + "; ".join(parts or ["no change"]) + "."


def _glossary_set_run(job, args: dict, ctx: ActionContext) -> dict:
    from . import glossary_files as gf
    name = _ref_name(job, args, ("glossary",))
    partner = args.get("partner")
    try:
        gf.set_file(job, name, by=ctx.by, trust=args.get("trust"),
                    ignored=args.get("ignored"), lang=args.get("lang"),
                    partner=(partner if not partner or "/" in partner
                             else f"glossary/{partner}"))
    except gf.ReadError as err:
        raise ActionError(409, str(err)) from None
    return {"status": "done", "file": name.split("/", 1)[1],
            **{k: args[k] for k in ("trust", "ignored", "lang", "partner")
               if k in args}}


# ---------------------------------------------------------------- drops

def _drop_number(job, args: dict) -> int:
    from . import drops as dr
    n = args.get("drop") or dr.open_drop(job)
    if n is None:
        raise ActionError(409, "no new version of the sources is waiting "
                               "for review")
    return int(n)


def _drop_describe(job, args: dict) -> str:
    from . import drops as dr
    n = _drop_number(job, args)
    info = dr.describe(job, n, sample=0)
    if info["review"].get("blockers"):
        raise ActionError(409, "; ".join(info["review"]["blockers"]))
    c = info["summary"]["counts"]
    work = info["summary"]["to_translate"]
    when = ("now" if job.approved("G3")
            else "once the current version's translations are reviewed (G3)")
    return (f"Confirm what changed in source version {n}: {c['added']} added, "
            f"{c['changed']} changed, {c['removed']} removed, "
            f"{c['returned']} returned, {c['renamed']} renamed, "
            f"{c['unchanged']} unchanged. It applies {when}: removed strings "
            f"are retired, and the {work} new, changed or returned strings "
            f"go through every step and gate after G0 again (AI work on "
            f"those strings only). Changed strings are revised from their "
            f"old translation; those a person had post-edited go back to "
            f"post-editing.")


def _drop_confirm(job, args: dict, ctx: ActionContext) -> dict:
    from . import drops as dr
    from .review import ReviewError
    n = _drop_number(job, args)
    from . import drop_apply
    try:
        dr.confirm(job, n, by=ctx.by)
    except ReviewError as err:
        raise ActionError(409, str(err)) from None
    out = {"status": "done", "drop": n, "confirmed_by": ctx.by}
    waiting = drop_apply.why_waiting(job)
    if waiting:
        out["applies"] = waiting
    elif ctx.start_pipeline is not None and not ctx.running:
        # applying it is the pipeline's next step (Job.derive)
        ctx.start_pipeline()
        out["applies"] = "now: the pipeline has started on the difference"
    return out


# ------------------------------------------------------------ reclassify

def _reclassify_uids(job, args: dict) -> List[str]:
    if not job.store.exists(2, "domain_labels"):
        raise ActionError(409, "source analysis has not run yet")
    scope = args.get("scope") or "unclassified"
    include_human = bool(args.get("include_human"))
    if scope == "unclassified":
        return gp.fix_uids(job, "unclassified")
    rows = sa.strings(job)
    if scope == "filter":
        chosen = {k: v for k, v in (args.get("filter") or {}).items() if v}
        if not chosen:
            raise ActionError(422, "a filter is needed (type, source, "
                                   "key_prefix, file, q or uids)")
        rows = sa.select(rows, **chosen)
    elif scope != "all":
        raise ActionError(422, "scope is unclassified, all or filter")
    return [r["uid"] for r in rows
            if include_human or r["source"] != "human"]


def _reclassify_describe(job, args: dict) -> str:
    uids = _reclassify_uids(job, args)
    scope = args.get("scope") or "unclassified"
    what = {"unclassified": "the unclassified strings", "all": "all strings",
            "filter": "the selected strings"}.get(scope, scope)
    kept = ("" if args.get("include_human")
            else " Corrections people made are kept.")
    return (f"Re-classify {len(uids)} strings with AI ({what}). About "
            f"{_ceil(len(uids), 40)} AI calls; every other label stays."
            + kept)


def _reclassify_run(job, args: dict, ctx: ActionContext) -> dict:
    uids = _reclassify_uids(job, args)
    if not uids:
        raise ActionError(409, "nothing to re-classify in that scope")
    root, job_id = job.store.root, job.job_id
    include_human = bool(args.get("include_human"))

    def task(factory):
        from .controller import Job
        provider = factory(None) if factory else None
        return sa.reclassify_uids(Job(root, job_id), uids, provider,
                                  by=ctx.by, include_human=include_human)

    return {**_background(ctx, f"Re-classify {len(uids)} strings with AI",
                          task), "count": len(uids)}


# ------------------------------------------------------------- LQA again

def _lqa_uids(job, args: dict) -> Tuple[str, str, Optional[frozenset]]:
    locale = _locale(job, args)
    scope = args.get("scope") or "post-edited"
    if scope not in lqa_rerun.SCOPES:
        raise ActionError(422, f"scope is one of {', '.join(lqa_rerun.SCOPES)}")
    try:
        uids = lqa_rerun.scope_uids(job._run_db(locale), scope, job)
    except ValueError as err:
        raise ActionError(409, str(err))
    if uids is not None and not uids:
        raise ActionError(409, f"no {locale} strings are "
                               f"{lqa_rerun.SCOPES[scope]}")
    return locale, scope, uids


def _lqa_describe(job, args: dict) -> str:
    locale, scope, uids = _lqa_uids(job, args)
    n = len(uids) if uids is not None else sum(
        1 for r in job._run_db(locale).all_segments()
        if (r.get("target") or "").strip())
    return (f"Run LQA again on {n} {locale} strings "
            f"({lqa_rerun.SCOPES[scope]})"
            + (", re-classifying string types first" if args.get("reclassify")
               else "")
            + f". About {_ceil(n, 20)} AI review calls plus verification; "
              f"writes a new LQA attempt and bug report. No approval or "
              f"string status changes.")


def _lqa_run(job, args: dict, ctx: ActionContext) -> dict:
    locale, scope, _uids = _lqa_uids(job, args)
    reclassify = bool(args.get("reclassify"))
    root, job_id = job.store.root, job.job_id

    def task(factory):
        from .controller import Job
        provider = factory(locale) if factory else None
        return lqa_rerun.rerun_lqa(Job(root, job_id), locale, scope=scope,
                                   reclassify_first=reclassify,
                                   provider=provider, by=ctx.by)

    label = f"LQA again · {locale} · {scope}" + (
        " · re-classify" if reclassify else "")
    return _background(ctx, label, task)


# ---------------------------------------------------------------- gaps

def _gap(job, args: dict) -> Tuple[str, Optional[str], List[str]]:
    kind = args.get("kind")
    if kind not in gp.KINDS:
        raise ActionError(422, f"kind is one of {', '.join(gp.KINDS)}")
    locale = None if kind == "unclassified" else _locale(job, args)
    try:
        uids = gp.fix_uids(job, kind, locale)
    except ValueError as err:
        raise ActionError(422, str(err)) from None
    return kind, locale, uids


def _gap_describe(job, args: dict) -> str:
    kind, locale, uids = _gap(job, args)
    meta = gp.KINDS[kind]
    calls = gp._ai_calls(kind, len(uids))
    return (f"{meta['fix']} for {len(uids)} {meta['label']}"
            + (f" · {locale}" if locale else "")
            + (f". About {calls} AI calls" if calls else "")
            + ". Only these strings are touched.")


def _gap_run(job, args: dict, ctx: ActionContext) -> dict:
    kind, locale, uids = _gap(job, args)
    if not uids:
        raise ActionError(409, "nothing to fix: this gap is already closed")
    if kind == "unclassified":
        return _reclassify_run(job, {"scope": "filter",
                                     "filter": {"uids": uids}}, ctx)
    if kind == "untranslated":
        if ctx.start_pipeline is None:
            raise ActionError(409, "resume the job to translate them")
        ctx.start_pipeline()
        return {"status": "running", "label": "Resume translation",
                "count": len(uids)}
    if kind == "pe_skipped":
        return _open_pe_session(job, locale, uids, ctx)
    root, job_id = job.store.root, job.job_id

    def task(factory):
        from .controller import Job
        provider = factory(locale) if factory else None
        return lqa_rerun.rerun_lqa(Job(root, job_id), locale, scope="all",
                                   uids=uids, provider=provider, by=ctx.by)

    return _background(ctx, f"LQA · {locale} · {len(uids)} strings", task)


def _open_pe_session(job, locale: str, uids: List[str],
                     ctx: ActionContext) -> dict:
    from .pe import source as pe_source
    from .pe.store import Conflict
    if ctx.pe_store is None:
        raise ActionError(409, "post-editing is not available here")
    wanted = set(uids)
    segments = [s for s in pe_source.job_segments(
        job.store.job_dir, locale, "all") if s["uid"] in wanted]
    try:
        session = ctx.pe_store.create_session(
            tenant_id=job.control.get("tenant_id") or "default",
            job_id=job.job_id, locale=locale,
            source_lang=job._intake().source_lang, scope="all",
            segments=segments, by=ctx.by,
            title=f"Accepted unedited at G3 · {locale}")
    except Conflict:
        raise ActionError(409, "a post-editing session is already open for "
                               "this language; finish it first") from None
    return {"status": "done", "label": "Post-editing session opened",
            "count": len(segments), "session_id": session["id"]}


# ------------------------------------------------------------- relabel

def _relabel_rows(job, args: dict) -> List[dict]:
    chosen = {k: v for k, v in (args.get("filter") or {}).items() if v}
    if not chosen:
        raise ActionError(422, "a filter is needed (type, source, "
                               "key_prefix, file, q or uids)")
    if not job.store.exists(2, "domain_labels"):
        raise ActionError(409, "source analysis has not run yet")
    return sa.select(sa.strings(job), **chosen)


def _relabel_describe(job, args: dict) -> str:
    rows = _relabel_rows(job, args)
    return (f"Set {len(rows)} strings to type {args.get('type')!r} as a "
            f"person's correction (kept by any later re-classification).")


def _relabel_run(job, args: dict, ctx: ActionContext) -> dict:
    from .schemas import Domain
    if args.get("type") not in {d.value for d in Domain}:
        raise ActionError(422, f"type is one of "
                               f"{', '.join(d.value for d in Domain)}")
    rows = _relabel_rows(job, args)
    changed = sa.relabel(job, [r["uid"] for r in rows], args["type"],
                         by=ctx.by, note=str(args.get("note") or ""))
    return {"status": "done", "selected": len(rows), "changed": changed}


# ---------------------------------------------------------------- undo

def _undo_gate(job, args: dict) -> str:
    from .rewind import latest_approved_gate
    gate = args.get("gate") or latest_approved_gate(job.control)
    if not gate:
        raise ActionError(409, "no approval to undo")
    return gate


def _undo_describe(job, args: dict) -> str:
    from .controller import GATE_NAMES
    from .rewind import UndoRefused
    gate = _undo_gate(job, args)
    approval = job.control["approvals"].get(gate, {})
    try:
        plan = job.undo_preview(gate, post_edits=args.get("_post_edits", ()),
                                best_effort=bool(args.get("best_effort")))
    except UndoRefused as err:
        raise ActionError(409, str(err)) from None
    return (f"Undo {gate} ({GATE_NAMES.get(gate, '')}), signed by "
            f"{approval.get('by', '?')} at {approval.get('at', '?')}: the job "
            f"goes back to waiting on {gate}; {len(plan.get('archive', []))} "
            f"later files are archived (not deleted); "
            f"{len(plan.get('reapply', []))} post-editing sessions are "
            f"applied again. Reason: {args.get('reason') or '(required)'}")


def _undo_run(job, args: dict, ctx: ActionContext) -> dict:
    from .rewind import UndoRefused
    if not str(args.get("reason") or "").strip():
        raise ActionError(422, "a reason is required to undo an approval")
    gate = _undo_gate(job, args)
    if ctx.running:
        raise ActionError(409, "the job is running; wait for it to stop")
    try:
        record = job.undo_approval(
            gate, by=ctx.by or "anonymous", reason=args["reason"],
            post_edits=args.get("_post_edits", ()),
            best_effort=bool(args.get("best_effort")))
    except UndoRefused as err:
        raise ActionError(409, str(err)) from None
    return {"status": "done", "gate": gate, "record": record}


# ------------------------------------- go back to a step / undo a version

def _estimate_line(plan: dict) -> str:
    est = plan.get("estimate") or {}
    if est.get("ai_calls"):
        line = (f"last time these steps made {est['ai_calls']} AI calls "
                f"(about {est.get('ai_tokens', 0):,} tokens); running them "
                f"again costs about as much")
    elif not est.get("unknown_steps"):
        line = "these steps made no AI calls"
    else:
        line = "their AI use was not recorded"
    if est.get("ai_calls") and est.get("unknown_steps"):
        line += f" ({est['unknown_steps']} more steps were not counted)"
    return line


def _plan_text(plan: dict, what: str, reason: str) -> str:
    cleared = ", ".join(sorted(plan.get("cleared") or {})) or "none"
    stages = []
    for step in plan.get("redo") or []:
        if step.get("phase") and step["phase"] not in stages:
            stages.append(step["phase"])
    return (f"{what}: {len(plan.get('superseded') or [])} steps are redone "
            f"({', '.join(stages) or 'none'}); approvals cleared: {cleared}; "
            f"{len(plan.get('archive') or [])} files and databases are "
            f"archived (not deleted); {len(plan.get('reapply') or [])} "
            f"post-editing sessions are applied again; "
            f"{_estimate_line(plan)}. The job waits for you to resume it. "
            f"Reason: {reason or '(required)'}")


def _step_arg(args: dict) -> int:
    try:
        return int(args.get("step"))
    except (TypeError, ValueError):
        raise ActionError(422, "which step? its number on the status "
                               "bar (#N)") from None


def _rewind_describe(job, args: dict) -> str:
    from .rewind import UndoRefused
    from .step_rewind import plan_rewind
    n = _step_arg(args)
    try:
        plan = plan_rewind(job, n, post_edits=args.get("_post_edits", ()))
    except UndoRefused as err:
        raise ActionError(409, str(err)) from None
    return _plan_text(plan.public(), f"Go back to the start of step {n}",
                      args.get("reason") or "")


def _rewind_run(job, args: dict, ctx: ActionContext) -> dict:
    from .rewind import UndoRefused
    from .step_rewind import rewind
    if not str(args.get("reason") or "").strip():
        raise ActionError(422, "a reason is required to go back")
    n = _step_arg(args)
    if ctx.running:
        raise ActionError(409, "the job is running; wait for it to stop")
    try:
        record = rewind(job, n, by=ctx.by or "anonymous",
                        reason=args["reason"],
                        post_edits=args.get("_post_edits", ()))
    except UndoRefused as err:
        raise ActionError(409, str(err)) from None
    return {"status": "done", "record": record}


def _version_arg(job, args: dict) -> int:
    rnd = job.control.get("drop_round") or {}
    try:
        return int(args.get("version") or rnd.get("n") or 0)
    except (TypeError, ValueError):
        raise ActionError(422, "which version?") from None


def _undo_version_describe(job, args: dict) -> str:
    from .rewind import UndoRefused
    from .step_rewind import plan_undo_version
    n = _version_arg(job, args)
    try:
        plan = plan_undo_version(job, n,
                                 post_edits=args.get("_post_edits", ()))
    except UndoRefused as err:
        raise ActionError(409, str(err)) from None
    return _plan_text(plan.public(),
                      f"Undo source version {n} (the job returns to version "
                      f"{n - 1} as it was when {n} applied; {n}'s review "
                      f"opens again)", args.get("reason") or "")


def _undo_version_run(job, args: dict, ctx: ActionContext) -> dict:
    from .rewind import UndoRefused
    from .step_rewind import undo_version
    if not str(args.get("reason") or "").strip():
        raise ActionError(422, "a reason is required to undo a version")
    n = _version_arg(job, args)
    if ctx.running:
        raise ActionError(409, "the job is running; wait for it to stop")
    try:
        record = undo_version(job, n, by=ctx.by or "anonymous",
                              reason=args["reason"],
                              post_edits=args.get("_post_edits", ()))
    except UndoRefused as err:
        raise ActionError(409, str(err)) from None
    return {"status": "done", "record": record}


# ------------------------------------------------------ client LQA rules

def _rule_describe(job, args: dict) -> str:
    return (f"Write an LQA rule from: {args.get('request') or '(required)'}"
            f". It is a proposal with sample matches; a person confirms it "
            f"(for this job or the client) on the LQA rules page before any "
            f"LQA uses it.")


def _rule_run(job, args: dict, ctx: ActionContext) -> dict:
    from . import lqa_rules
    request = str(args.get("request") or "").strip()
    if not request:
        raise ActionError(422, "say what the rule should check")
    locale = args.get("locale")
    provider = ctx.factory(locale) if ctx.factory else None
    try:
        rule = lqa_rules.propose(job, request, by=ctx.by, locale=locale,
                                 provider=provider)
    except lqa_rules.RuleError as err:
        raise ActionError(409, str(err)) from None
    return {"status": "proposed", "rule": rule.id, "name": rule.name,
            "kind": rule.kind,
            "matches": rule.samples.get("counts"),
            "where": "LQA rules page: confirm, correct or discard it"}


# ---------------------------------------------------------- source issues

def _source_uid(job, args: dict) -> str:
    """The string by uid, by key, or by its exact source text."""
    want = str(args.get("uid") or args.get("key") or args.get("source")
               or "").strip()
    if not want:
        raise ActionError(422, "which string? its key or source text")
    for u in job._uniques():
        if want == u.uid or want in u.keys or want == u.text:
            return u.uid
    raise ActionError(404, f"no source string matches {want!r}")


def _issue_describe(job, args: dict) -> str:
    return (f"Label the source of {args.get('key') or args.get('uid') or args.get('source')}"
            f" as a {args.get('category') or 'source'} issue: "
            f"{args.get('note') or '(a note is required)'}. It goes on the "
            f"client's query sheet (Sources → Source issues).")


def _issue_run(job, args: dict, ctx: ActionContext) -> dict:
    from . import source_issues as si
    uid = _source_uid(job, args)
    try:
        issue = si.raise_issue(job, uid, category=str(
            args.get("category") or "other"), note=str(args.get("note") or ""),
            suggested_fix=str(args.get("suggested_fix") or ""),
            locale=args.get("locale"), by=ctx.by)
    except si.IssueError as err:
        raise ActionError(422, str(err)) from None
    return {"status": "raised", "issue": issue["ref"] or issue["id"],
            "source": issue["instances"][0]["source"],
            "where": "Sources → Source issues (query sheet for the client)"}


def _check_describe(job, args: dict) -> str:
    from .source_checks import BATCH_STRINGS
    n = len(job._uniques())
    if args.get("ai") is False:
        return (f"Check the source of {n} strings with the rules (no AI). "
                f"What is found is suggested on Sources → Source issues.")
    return (f"Check the source of {n} strings for problems to ask the "
            f"client about: rules, then about {_ceil(n, BATCH_STRINGS) + 2} "
            f"AI calls. What is found is suggested on Sources → Source "
            f"issues; strings already raised or dismissed are skipped.")


def _check_run(job, args: dict, ctx: ActionContext) -> dict:
    root, job_id = job.store.root, job.job_id
    ai = args.get("ai") is not False

    def task(factory):
        from .controller import Job
        from .source_checks import run_for_job
        provider = factory(None) if (factory and ai) else None
        return run_for_job(Job(root, job_id), provider, ai=ai,
                           by=ctx.by or "anonymous")

    return _background(ctx, "Check the source for issues", task)


# ------------------------------------------------------------ languages

def _languages_plan(job, args: dict):
    from . import job_languages
    try:
        return job_languages.plan(job, args)
    except ValueError as err:
        raise ActionError(409, str(err)) from None


def _languages_describe(job, args: dict) -> str:
    _intake, changes = _languages_plan(job, args)
    if not changes:
        return "The job's languages are already standard; nothing changes."
    return ("Change this job's languages: " + "; ".join(changes)
            + ". Nothing else about the job changes.")


def _languages_run(job, args: dict, ctx: ActionContext) -> dict:
    from . import job_languages
    if ctx.running:
        raise ActionError(409, "the job is running; wait for it to stop")
    _languages_plan(job, args)
    return job_languages.apply(job, args, by=ctx.by)


# ------------------------------------------------------------ registry

ACTIONS: Dict[str, JobAction] = {a.name: a for a in [
    JobAction(
        name="reclassify",
        summary=("re-run classification of this job's own strings with the "
                 "AI (string types: dialogue, ui, item_desc, system, map, "
                 "marketing). Default scope: the unclassified ones; `all` "
                 "for every string; `filter` for a selection. People's "
                 "corrections are kept unless include_human."),
        args_doc='{"scope": "unclassified|all|filter", "filter": {"type": "", '
                 '"source": "", "key_prefix": "", "file": "", "q": ""}, '
                 '"include_human": false}',
        synonyms=("re-classify", "reclassify", "re-classification",
                  "classify again", "relabel with ai", "redo the types",
                  "重新分类", "重新归类", "再分类"),
        http="POST /jobs/{job_id}/source-analysis/reclassify",
        lead_only=False, confirm=True, background=True,
        describe=_reclassify_describe, run=_reclassify_run),
    JobAction(
        name="use_existing_translations",
        summary=("decide what happens to translations the source files "
                 "already hold: `review` makes them this job's translations "
                 "for that language (AI fills only empty entries, LQA checks "
                 "all); `ignore` translates everything fresh. The job facts "
                 "say when a file holds translations."),
        args_doc='{"use": "review|ignore", "locale": "<target>"}',
        synonyms=("already translated", "existing translation",
                  "review the translation", "check the translation",
                  "translate fresh", "ignore the translation",
                  "已有翻译", "已经翻译", "现有译文", "审校译文"),
        http="PUT /jobs/{job_id}/sources/existing",
        lead_only=False, confirm=True, background=False,
        describe=_existing_describe, run=_existing_run),
    JobAction(
        name="write_intake_script",
        summary=("let the AI write the script that reads a source file with "
                 "no built-in reader, or revise it: `correction` is what the "
                 "operator says is wrong with what it reads. Runs in the "
                 "background; the operator then checks the result on Source "
                 "files and confirms it."),
        args_doc='{"file": "<source file>", "correction": "<what is wrong, '
                 'optional>", "instruction": "<optional>"}',
        synonyms=("read it with AI", "intake script", "can't read the file",
                  "the file is not supported", "wrong column", "wrong rows",
                  "fix the script", "读取脚本", "读不了这个文件", "读错了"),
        http="POST /jobs/{job_id}/sources/script",
        lead_only=False, confirm=True, background=True,
        describe=_script_write_describe, run=_script_write_run),
    JobAction(
        name="confirm_intake_script",
        summary=("confirm that a source file's intake script reads it "
                 "correctly: ingest may use it, and it is saved for the "
                 "client so the next file with that layout needs no AI."),
        args_doc='{"file": "<source file>"}',
        synonyms=("confirm the script", "the extraction is right",
                  "looks right", "确认脚本", "读取正确"),
        http="PUT /jobs/{job_id}/sources/script/confirm",
        lead_only=False, confirm=True, background=False,
        describe=_script_confirm_describe, run=_script_confirm_run),
    JobAction(
        name="set_tm_file",
        summary=("set how an earlier-translations (TM) file is used: `trust` "
                 "is locked (final, no post-editing; leads only), reuse "
                 "(reused and checked by LQA), post_edit (each reused string "
                 "goes to a person) or reference (never reused), null for the "
                 "agent's recommendation; `lang` says which language a "
                 "single-language file is in; `partner` names the source-"
                 "language file a translated file pairs with. The job facts "
                 "and the References list show each file's recommendation."),
        args_doc=('{"file": "<TM file>", "trust": "locked|reuse|post_edit|'
                  'reference|null", "lang": "<locale, optional>", '
                  '"partner": "<file, optional>"}'),
        synonyms=("translation memory", "previous translation", "old "
                  "translation", "lock the translation", "reuse the "
                  "translation", "TM", "翻译记忆", "以前的翻译", "旧译文",
                  "锁定译文"),
        http="PUT /jobs/{job_id}/references/tm",
        lead_only=False, confirm=True, background=False,
        describe=_tm_set_describe, run=_tm_set_run),
    JobAction(
        name="set_glossary_file",
        summary=("decide how a client glossary file is used: `trust` locked "
                 "(terms enforced on every string, the default), preferred "
                 "(suggestions a person approves at G1), dnt (a list of "
                 "names kept as written, untranslated; one column is "
                 "enough) or forbidden (renderings that must never appear; "
                 "a one-language list is banned everywhere in it). A status "
                 "column decides single rows. `ignored` true takes "
                 "its terms out and lets G1 go ahead without it; `lang` and "
                 "`partner` for a single-language file. G1 cannot be approved "
                 "while a glossary file is unread unless it is ignored."),
        args_doc=('{"file": "<glossary file>", '
                  '"trust": "locked|preferred|dnt|forbidden", '
                  '"ignored": true|false, "lang": "<optional>", '
                  '"partner": "<optional>"}'),
        synonyms=("client glossary", "glossary file", "ignore the glossary",
                  "preferred terms", "do not translate", "forbidden terms",
                  "客户术语表", "忽略术语表", "不翻译", "禁用词"),
        http="PUT /jobs/{job_id}/references/glossary",
        lead_only=False, confirm=True, background=False,
        describe=_glossary_set_describe, run=_glossary_set_run),
    JobAction(
        name="read_reference_file",
        summary=("let the AI read a translation-memory or glossary file that "
                 "no built-in reader can, in the sandbox, checking the pairs "
                 "it finds; `correction` says what was wrong with the last "
                 "reading. Runs in the background; a person then confirms "
                 "the result."),
        args_doc=('{"file": "<TM or glossary file>", "instruction": '
                  '"<optional>", "correction": "<optional>"}'),
        synonyms=("read the translation memory", "can't read the TM",
                  "can't read the glossary", "读取翻译记忆", "读取术语表"),
        http="POST /jobs/{job_id}/references/tm/script",
        lead_only=False, confirm=True, background=True,
        describe=_tm_read_describe, run=_tm_read_run),
    JobAction(
        name="confirm_reference_script",
        summary=("confirm that the AI read a translation-memory or glossary "
                 "file correctly: it is then used, and the script is saved "
                 "for the client."),
        args_doc='{"file": "<TM or glossary file>"}',
        synonyms=("the TM reading is right", "the glossary reading is right",
                  "确认翻译记忆", "确认术语表"),
        http="PUT /jobs/{job_id}/references/tm/script/confirm",
        lead_only=False, confirm=True, background=False,
        describe=_tm_confirm_describe, run=_tm_confirm_run),
    JobAction(
        name="confirm_drop",
        summary=("confirm the comparison of a new version of the job's "
                 "sources (a drop): which strings were added, changed, "
                 "removed, returned or renamed. The job facts say when one "
                 "is waiting."),
        args_doc='{"drop": <number, optional>}',
        synonyms=("new version", "new drop", "updated file", "what changed",
                  "the diff is right", "新版本", "更新的文件", "增量"),
        http="PUT /jobs/{job_id}/drops/{n}/confirm",
        lead_only=False, confirm=True, background=False,
        describe=_drop_describe, run=_drop_confirm),
    JobAction(
        name="rerun_lqa",
        summary=("run LQA again on this job's translations for one language: "
                 "post-edited strings (default), everything sent to "
                 "post-editing (pe), or all; optionally re-classify first. "
                 "Writes a new LQA attempt and client bug report; changes no "
                 "approval or string status."),
        args_doc='{"locale": "<target>", "scope": "post-edited|pe|all", '
                 '"reclassify": false}',
        synonyms=("run lqa again", "re-run lqa", "rerun lqa", "lqa again",
                  "check again", "re-check", "review the post-edited",
                  "post-edited text", "bug report again",
                  "重新审校", "重新质检", "再跑一次lqa", "再跑"),
        http="POST /jobs/{job_id}/lqa/rerun",
        lead_only=True, confirm=True, background=True,
        describe=_lqa_describe, run=_lqa_run),
    JobAction(
        name="fix_gap",
        summary=("fix one gap — strings a step missed — touching only those "
                 "strings: unclassified (re-classify), lqa_unreviewed / "
                 "lqa_stale (LQA on just them), untranslated (resume), "
                 "pe_skipped (a PE session with just them). The job facts "
                 "list the open gaps."),
        args_doc='{"kind": "unclassified|lqa_unreviewed|lqa_stale|'
                 'untranslated|pe_skipped", "locale": "<target>"}',
        synonyms=("missed", "miss", "gap", "fix the", "not reviewed",
                  "never reviewed", "skipped", "unedited", "changed after",
                  "unclassified", "漏掉", "遗漏", "没有审校", "没审"),
        http="POST /jobs/{job_id}/gaps/fix",
        lead_only=True, confirm=True, background=True,
        describe=_gap_describe, run=_gap_run),
    JobAction(
        name="relabel",
        summary=("set the string type of a selection by hand, as a person's "
                 "correction that no re-classification overrides."),
        args_doc='{"type": "dialogue|ui|map|item_desc|system|marketing", '
                 '"filter": {"source": "fallback", "key_prefix": "", '
                 '"file": "", "q": ""}, "note": ""}',
        synonyms=("set the type", "mark as dialogue", "change the type",
                  "relabel", "改成对话", "改类型"),
        http="POST /jobs/{job_id}/source-analysis/labels",
        lead_only=False, confirm=True, background=False,
        describe=_relabel_describe, run=_relabel_run),
    JobAction(
        name="set_languages",
        summary=("set this job's source and target languages, as standard "
                 "codes (cn -> zh-CN, jp -> ja). With no arguments it "
                 "standardizes the current codes. The source language can "
                 "change until ingest, targets until the glossary step."),
        args_doc='{"source_lang": "<code>", "target_locales": ["<code>"]}',
        synonyms=("standardize the locale", "locale code", "language code",
                  "target language", "change the language", "add a language",
                  "wrong locale", "zh-cn", "目标语言", "语言代码", "改语言",
                  "加一个语言"),
        http="PUT /jobs/{job_id}/languages",
        lead_only=False, confirm=True, background=False,
        describe=_languages_describe, run=_languages_run),
    JobAction(
        name="undo_approval",
        summary=("undo the most recent sign-off (gate): the job goes back to "
                 "waiting on it; later work is archived, post-editing written "
                 "back since is applied again. A reason is required."),
        args_doc='{"gate": "<latest>", "reason": "<why>", "best_effort": false}',
        synonyms=("undo", "revert", "un-approve", "unapprove", "go back",
                  "approved by mistake", "撤销", "撤回", "回退"),
        http="POST /jobs/{job_id}/approvals/{gate}/undo",
        lead_only=True, confirm=True, background=False,
        describe=_undo_describe, run=_undo_run),
    JobAction(
        name="propose_lqa_rule",
        summary=("write a client LQA rule from a request ('flag UI strings "
                 "over 20 characters', 'don't flag 金币 as coins'): a check "
                 "that adds findings, or a suppression of findings someone "
                 "says are wrong. Only a proposal with sample matches; a "
                 "person confirms it on the LQA rules page."),
        args_doc='{"request": "<the rule in words>", "locale": "<optional>"}',
        synonyms=("lqa rule", "custom check", "always flag",
                  "stop flagging", "false positive", "自定义检查"),
        http="POST /jobs/{job_id}/lqa/rules",
        lead_only=False, confirm=False, background=False,
        describe=_rule_describe, run=_rule_run),
    JobAction(
        name="flag_source_issue",
        summary=("label a problem in the client's SOURCE text (not the "
                 "translation) — a typo, punctuation, a rule stated two "
                 "ways, a thing named two ways, test text, a sentence "
                 "assembled in code — with the question for the client. "
                 "It goes on the job's source query sheet."),
        args_doc=('{"key": "<key, uid or exact source>", "category": '
                  '"rule_conflict|terminology|scope|concatenation|layout|'
                  'typo|punctuation|grammar|ambiguous|markup|other", '
                  '"note": "<what is wrong / the question>", '
                  '"suggested_fix": "<optional>"}'),
        synonyms=("source issue", "source error", "source typo",
                  "ask the client", "dev query", "源文问题", "原文错误"),
        http="POST /jobs/{job_id}/source-issues",
        lead_only=False, confirm=False, background=False,
        describe=_issue_describe, run=_issue_run),
    JobAction(
        name="check_source",
        summary=("look for problems in the client's SOURCE text to ask "
                 "them about — typos, punctuation, test text, sentences "
                 "assembled in code, one thing named several ways, a rule "
                 "stated with different values — and suggest them on "
                 "Sources → Source issues. `ai: false` for the rules only."),
        args_doc='{"ai": true}',
        synonyms=("check the source", "source check", "find source issues",
                  "detect source problems", "检查源文", "源文问题检查"),
        http="POST /jobs/{job_id}/source-issues/detect",
        lead_only=False, confirm=True, background=True,
        describe=_check_describe, run=_check_run),
    JobAction(
        name="rewind_to_step",
        summary=("go back to the start of a step of the current source "
                 "version (#N on the status bar): later steps are redone, "
                 "approvals since are cleared, files archived, post-editing "
                 "written back since is applied again. A reason is required; "
                 "the job then waits to be resumed."),
        args_doc='{"step": <N>, "reason": "<why>"}',
        synonyms=("go back to step", "rewind", "redo from",
                  "run again from", "重做"),
        http="POST /jobs/{job_id}/rewind",
        lead_only=True, confirm=True, background=False,
        describe=_rewind_describe, run=_rewind_run),
    JobAction(
        name="undo_version",
        summary=("undo the source version the job is on: the job returns to "
                 "the previous version as it was when this one applied, and "
                 "this version's review opens again. A reason is required."),
        args_doc='{"version": <n, default the current>, "reason": "<why>"}',
        synonyms=("undo version", "undo the drop", "roll back the version",
                  "撤销版本"),
        http="POST /jobs/{job_id}/versions/{n}/undo",
        lead_only=True, confirm=True, background=False,
        describe=_undo_version_describe, run=_undo_version_run),
]}


#: Actions that put the job back: post-editing written back since must be
#: applied again, so they need the job's written-back sessions.
REAPPLY_PE = ("undo_approval", "rewind_to_step", "undo_version")


def written_back(pe_store, job_id: str) -> List[dict]:
    """The job's written-back PE sessions, with their decided edits."""
    if pe_store is None:
        return []
    out = []
    for session in pe_store.sessions_for_job(job_id):
        if not session.get("written_back_at"):
            continue
        out.append({"id": session["id"], "kind": session["kind"],
                    "locale": session["locale"],
                    "written_back_at": session["written_back_at"],
                    "edits": pe_store.decided(session["id"])})
    return out


def _with_post_edits(name: str, job, args: dict, pe_store) -> dict:
    if name in REAPPLY_PE and "_post_edits" not in args \
            and pe_store is not None:
        return {**args, "_post_edits": written_back(pe_store, job.job_id)}
    return args


def run(name: str, job, args: dict, ctx: ActionContext) -> dict:
    """Run an action after the checks every surface shares."""
    action = ACTIONS[name]
    if action.lead_only and not ctx.is_lead:
        raise ActionError(403, f"only a lead can {name.replace('_', ' ')}")
    return action.run(job, _with_post_edits(name, job, args, ctx.pe_store),
                      ctx)


def describe(name: str, job, args: dict, pe_store=None) -> str:
    """The confirmation a person sees, with this call's scope and cost."""
    return ACTIONS[name].describe(
        job, _with_post_edits(name, job, args, pe_store))


def system_section() -> str:
    """The chat's tool list entries for every job action."""
    lines = ["JOB ACTIONS — change this job; each asks the operator to "
             "confirm first, showing scope and cost:"]
    for a in ACTIONS.values():
        lines.append(f'- {{"tool": "{a.name}", "args": {a.args_doc}}} — '
                     f"{a.summary}")
    return "\n".join(lines)


def tool_result(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, default=str)
