"""The Job Controller — the thing that guarantees agents never control the
loop (design §1).

A boring, deterministic state machine: it scans the artifact tree, computes
the stage, checks gate status, and invokes exactly one stage executor per
`next_step` call. Artifacts are authoritative; LangGraph is a demoted stage
executor whose checkpoints never outlive a stage-run.

Gate holds live in controller state (job.json in v0 — the Postgres row of
the design doc), surfaced by `status`, resolved by a human `approve` action
that flips the record — never by resuming a thread.

Phase machine (LIFECYCLE):
    INTAKE ─G0─▶ INGEST ─▶ CONTEXT ─▶ ASSET ─G1─▶ PILOT ─G2─▶ PRODUCTION
       ─▶ LQA ─G3─▶ TESTING ─G4─▶ RELEASE ─G5─▶ INCREMENTAL
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import glossary_memory
from .glossary import Glossary, merge_case_variants
from .graphs.asset import (AssetConfig, build_t1_from_delta, health_check,
                           run_asset_stage)
from .graphs.context import ContextConfig, run_context_stage
from .graphs.lqa import LQAConfig, LQAContext, run_lqa_stage
from .graphs.stages import (build_manifest, emit_translations, run_market_analysis,
                            run_marketing, run_testing_stage)
#: RunDB resolution of a string confirmed in an approved post-editing
#: session (stage 6), what the G3 panel counts as post-edited; defined
#: with the translate graph, which routes such strings back (#125).
from .graphs.translate import (POST_EDITED, StageContext, TranslateConfig,
                               assemble_mtpe_queue, run_translate_stage)
from .gate_checks import GateConfig
from . import lqa_rules, references
from .ingest import run_ingest
from .llm import EchoProvider, Provider
from .memory import RunDB, TenantMemory, TranslationMemory
from .observation import (ACCEPTED, FIRST, G3_ACCEPTED, G3_EDITED,
                          ObservationLog)
from .schemas import (DeliverablesManifest, DomainLabels, GlossaryDelta,
                      HealthReport, IngestReport,
                      IntakeBrief, LQAReport, MarketReport, MTPEQueue,
                      SmokeResult, SourceBatch, StyleBrief, TestPlan,
                      TranslateRunSummary, UniqueString)
from .store import ArtifactError, JobStore

#: Per-locale record of post-edited text awaiting LQA (#85), kept out of
#: job.json so a background LQA run never races other control writes.
POST_EDIT_LQA_FILE = "post_edit_lqa.json"

GATES = [("G0", "scope sign-off"),
         # #66: a person checks the string types and style brief before
         # they steer the glossary, translation, MTPE and LQA. Opt-in per
         # job (control["source_review"]); web jobs opt in by default.
         ("SA", "source analysis review"),
         ("G1", "asset lock"),
         ("G2", "pilot sign-off"), ("G3", "flagged-strings review"),
         ("G4", "test sign-off"), ("G5", "delivery sign-off")]
GATE_NAMES = dict(GATES)

log = logging.getLogger(__name__)

ProviderFactory = Callable[[str], Provider]   # locale -> provider


@dataclass
class Stage:
    phase: str
    action: str
    gate: Optional[str] = None      # set ⇒ hard stop, waiting on a human
    target: Optional[str] = None    # locale, when the step is per-locale
    detail: Optional[str] = None


class ApprovalBlocked(ValueError):
    """A gate is pending but something must happen before it is approved."""


class Job:
    def __init__(self, root: Path, job_id: str):
        self.store = JobStore(Path(root), job_id)
        self.job_id = job_id

    # -------------------------------------------------------------- init

    @classmethod
    def init(cls, root: Path, job_id: str, *, intake: IntakeBrief,
             source_files: List[str], pilot_size: int = 30,
             tester_hours: float = 8.0,
             source_review: bool = False) -> "Job":
        job = cls(root, job_id)
        if job.store.job_json.exists():
            raise RuntimeError(f"job {job_id} already exists")
        job.store.save_control({
            "job_id": job_id, "tenant_id": intake.tenant_id,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source_files": source_files, "pilot_size": pilot_size,
            "tester_hours": tester_hours, "approvals": {},
            "source_review": {"enabled": bool(source_review),
                              "reviewer": None}})
        # The intake form is the job's constitution — the first artifact.
        job.store.write(0, "intake", intake, produced_by="human:intake-form")
        return job

    # ------------------------------------------------------------- state

    @property
    def control(self) -> dict:
        return self.store.load_control()

    def approved(self, gate: str) -> bool:
        return gate in self.control["approvals"]

    def approve(self, gate: str, *, by: str, note: Optional[str] = None) -> None:
        """A human action — the only thing that clears a gate (design §7)."""
        if gate not in GATE_NAMES:
            raise ValueError(f"unknown gate {gate!r}")
        pending = self.derive().gate
        if pending != gate:
            raise ValueError(
                f"{gate} is not the pending gate "
                f"(currently {'waiting on ' + pending if pending else 'no gate pending'})")
        blockers = self.gate_blockers(gate)
        if blockers:
            raise ApprovalBlocked(f"{gate} cannot be approved yet: "
                                  + " ".join(blockers))
        self._snapshot_before_gate(gate)
        control = self.control
        control["approvals"][gate] = {
            "by": by, "note": note,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        self.store.save_control(control)
        if gate == "G1":
            self._freeze_glossaries(by=by)
        if gate == "G3":
            self._absorb_flagged()

    # ------------------------------------------------------------ undo

    def _snapshot_before_gate(self, gate: str) -> None:
        """The state an undo of `gate` returns to (#39, rewind.py)."""
        from .rewind import take_snapshot
        take_snapshot(self, gate)

    def undo_preview(self, gate: str, *, post_edits=(),
                     best_effort: bool = False) -> dict:
        """What undoing `gate` would restore, archive and re-apply.
        Raises rewind.UndoRefused when it cannot be undone."""
        from .rewind import plan_undo
        return plan_undo(self, gate, post_edits=post_edits,
                         best_effort=best_effort).public()

    def undo_approval(self, gate: str, *, by: str, reason: str,
                      post_edits=(), best_effort: bool = False) -> dict:
        """Undo the most recent approval (one gate at a time) and return
        the audit record appended to `job.json` `revocations`."""
        from .rewind import undo
        return undo(self, gate, by=by, reason=reason, post_edits=post_edits,
                    best_effort=best_effort)

    def reapply_post_edits(self, session: dict) -> dict:
        """Apply a written-back PE session again after an undo restored the
        job to before it: {id, kind, locale, edits}."""
        if session["kind"] == "glossary":
            return self.apply_glossary_edits(
                session["locale"], session["edits"], by="undo",
                session_id=session["id"])
        return self.apply_post_edits(
            session["locale"], session["edits"], by="undo",
            session_id=session["id"])
    # ------------------------------------------------------- gate checks

    def gate_blockers(self, gate: str) -> List[str]:
        """Reasons `gate` must not be approved now (#81). Each is a full
        sentence naming what to do."""
        out: List[str] = []
        if gate == "G1":
            # #143: a client glossary that is not applied must not be
            # locked out of the glossary without anyone noticing.
            from .glossary_files import blockers
            out += blockers(self)
            # A locked term this approval would change (a later version
            # of the sources): kept or accepted by a person first.
            from .glossary_history import blockers as locked_changes
            out += locked_changes(self)
        if gate == "G3":
            from .pe.store import default_db_path, unsubmitted_work
            for session in unsubmitted_work(default_db_path(self.store.root),
                                            self.job_id):
                out.append(
                    f"post-editing session {session['session_id'][:8]} "
                    f"({session['locale']}, {session['status']}) has "
                    f"{session['decided']} decided strings that are not "
                    f"written back — submit and approve it first, or the "
                    f"machine translations are accepted instead.")
            for locale, info in self.post_edit_lqa_pending().items():
                out.append(
                    f"LQA has not reviewed the post-edited {locale} text "
                    f"written back at {info['written_back_at']} "
                    f"({info['applied']} strings). It starts by itself "
                    f"after a write-back; if it failed or never started, "
                    f"use Run LQA again on the post-edited strings.")
        return out

    #: Below this share of translated strings reviewed, G3 shows a warning.
    MIN_LQA_COVERAGE = 0.8

    def gate_warnings(self, gate: Optional[str]) -> List[str]:
        """What a person approving `gate` should know (#81, #38, #66): LQA
        coverage per locale and strings left unclassified. Warnings never
        block; `gate_blockers` does."""
        if gate == "SA":
            from .source_analysis import label_warnings
            share = self.unclassified_share()
            return ([f"{share:.0%} of the strings could not be classified; "
                     f"filter by 'unclassified' and set their type."]
                    if share else []) + label_warnings(self)
        if gate != "G3":
            return []
        out: List[str] = []
        try:
            intake = self._intake()
        except Exception:
            return out
        from . import drop_apply
        work = drop_apply.work_uids(self)
        for locale in intake.target_locales:
            report = self._latest_lqa_report(locale)
            if report is None:
                continue
            total = report.segments_total
            if total is None or work is not None:
                # #125: in a later version LQA covers its difference
                total = sum(1 for r in self._run_db(locale).all_segments()
                            if (r.get("target") or "").strip()
                            and (work is None or r["uid"] in work))
            if total and report.checked / total < self.MIN_LQA_COVERAGE:
                out.append(
                    f"LQA reviewed {report.checked} of {total} translated "
                    f"{locale} strings ({report.checked / total:.0%}). Run "
                    f"LQA again on this locale before approving.")
        share = self.unclassified_share()
        if share > 0.5:
            out.append(
                f"{share:.0%} of the strings were never classified (all "
                f"treated as UI). Re-classify them with AI (Needs attention "
                f"or the CONTEXT stage), then review them with LQA, so "
                f"dialogue and descriptions get the right review.")
        return out

    def _latest_lqa_report(self, locale: str):
        name = f"lqa_report.{locale}"
        attempt = self.store.find_attempt(5, name)
        if attempt is None:
            return None
        return self.store.read(5, name, LQAReport, attempt=attempt)

    # ------------------------------------------------------------ derive

    def derive(self) -> Stage:
        """Stage detection: derived from artifacts, then gate records —
        state can't lie because there is no free-floating status field.

        After a new version of the sources applies (#125, drop_apply) the
        same path runs again on its difference: the stage says which
        version it is working on."""
        stage = self._derive()
        rnd = self.control.get("drop_round")
        if rnd and stage.phase != "INCREMENTAL":
            note = f"source version {rnd['n']}"
            stage.detail = f"{note}; {stage.detail}" if stage.detail else note
        return stage

    def _round(self) -> Optional[dict]:
        return self.control.get("drop_round")

    def _lqa_done(self, locale: str) -> bool:
        """An LQA report for `locale` in this round (#125): in a round,
        only attempts opened since the drop applied count."""
        attempt = self.store.find_attempt(5, f"lqa_report.{locale}")
        rnd = self._round()
        if attempt is None:
            return False
        return rnd is None or attempt >= rnd["s5_from"]

    def _derive(self) -> Stage:
        from . import drop_apply
        store = self.store
        if not store.exists(0, "intake"):
            return Stage("INTAKE", "waiting on intake form")
        intake = store.read(0, "intake", IntakeBrief)
        locales = intake.target_locales

        if not store.exists(0, "market_report"):
            return Stage("INTAKE", "run market analysis (Market Analyst)")
        if not self.approved("G0"):
            return Stage("INTAKE", "review intake + market report", gate="G0")

        if not store.exists(1, "strings"):
            return Stage("INGEST", "ingest source files (deterministic)")
        ready = drop_apply.ready(self)
        if ready is not None:
            return Stage("INGEST", f"apply source version {ready} (its "
                                   f"comparison was confirmed)")
        if not store.exists(2, "style_brief"):
            return Stage("CONTEXT",
                         "style analysis + domain classification")
        rnd = self._round()
        if rnd and not rnd.get("classified"):
            return Stage("CONTEXT", "classify the new and changed strings")
        if self.source_review_enabled() and not self.approved("SA"):
            if not store.exists(2, "source_report"):
                return Stage("CONTEXT", "build the source analysis report")
            return Stage("CONTEXT", "review string types and style brief",
                         gate="SA")
        if not store.exists(3, "glossary_delta"):
            return Stage("ASSET", "terminologist extraction")
        for locale in locales:
            if not store.exists(3, f"health.{locale}"):
                return Stage("ASSET", "glossary health check", target=locale)
        blockers = [locale for locale in locales
                    if store.read(3, f"health.{locale}", HealthReport).blockers]
        if blockers:
            return Stage("ASSET",
                         f"fix glossary blockers for {', '.join(blockers)}",
                         detail="G1 refuses to open while blockers exist")
        if not self.approved("G1"):
            return Stage("ASSET", "dev team reviews + locks the glossary",
                         gate="G1")

        for locale in locales:
            if not store.exists(4, f"run_summary.pilot.{locale}"):
                return Stage("PILOT", "pilot module, critic mode = all",
                             target=locale)
        if not self.approved("G2"):
            return Stage("PILOT", "client reviews the pilot", gate="G2")

        for locale in locales:
            if not store.exists(4, f"run_summary.production.{locale}"):
                return Stage("PRODUCTION", "full translate loop",
                             target=locale)
        for locale in locales:
            # The newest attempt HOLDING this locale's report: a re-run
            # (#80) or an external audit opens an attempt with one
            # locale's report, which must not make the others look missing.
            if not self._lqa_done(locale):
                return Stage("LQA", "tier cascade + verifier", target=locale)
        for locale in locales:
            if not store.exists(4, f"mtpe_queue.{locale}"):
                return Stage("FLAGGED", "assemble escalation package",
                             target=locale)
        if not self.approved("G3"):
            return Stage("FLAGGED", "human reviews flagged strings + MTPE queue",
                         gate="G3", detail=self._post_edit_progress(locales))

        for locale in locales:
            if not store.exists(6, f"test_plan.{locale}"):
                return Stage("TESTING", "generate in-game test plan",
                             target=locale)
        if not self.approved("G4"):
            return Stage("TESTING", "testers execute the plan", gate="G4")

        for locale in locales:
            if not store.exists(7, f"marketing_kit.{locale}"):
                return Stage("RELEASE", "marketing kit + store copy",
                             target=locale)
        if not store.exists(7, "manifest"):
            return Stage("RELEASE", "emit deliverables manifest")
        if not self.approved("G5"):
            return Stage("RELEASE", "client delivery sign-off", gate="G5")

        waiting = drop_apply.why_waiting(self)
        return Stage("INCREMENTAL", "delivered; upload a new version of the "
                                    "sources on Source files to continue",
                     detail=waiting)

    # -------------------------------------------------------------- next

    def next_step(self, provider_factory: Optional[ProviderFactory] = None,
                  *, dry_run: bool = False) -> Stage:
        """Run exactly one stage step, or report the pending gate. All
        artifact writes happen HERE — stage executors and agents return
        typed objects (design §7)."""
        stage = self.derive()
        if stage.gate:
            return stage
        handler = {
            "INTAKE": self._do_intake, "INGEST": self._do_ingest,
            "CONTEXT": self._do_context, "ASSET": self._do_asset,
            "PILOT": self._do_translate, "PRODUCTION": self._do_translate,
            "LQA": self._do_lqa, "FLAGGED": self._do_flagged,
            "TESTING": self._do_testing, "RELEASE": self._do_release,
        }.get(stage.phase)
        if handler is None:
            return stage                    # INCREMENTAL: nothing to run
        provider = self._provider(stage, provider_factory, dry_run)
        # Timed, with its outputs kept as they were (#72, timeline.py).
        from .timeline import recording
        with recording(self, phase=stage.phase, action=stage.action,
                       target=stage.target):
            handler(stage, provider, dry_run)
        return stage

    def smoke(self, provider_factory: Optional[ProviderFactory] = None,
              *, size: int = 5,
              locales: Optional[List[str]] = None) -> List[SmokeResult]:
        """Pre-flight: run the REAL model on a few strings per locale and
        report what the batch would do, without touching the job.

        `dry_run` already existed and does not answer this question: it
        swaps in `EchoProvider`, so it exercises the plumbing and never
        sends a prompt. Every wrong-configuration bug this repo has hit
        was invisible to it — most recently an audit that reviewed
        Japanese under Simplified Chinese rules, because the locale was
        resolved from the intake order rather than the input. A batch of
        400 strings then returns 400 confident findings, which reads like
        a quality catastrophe rather than a config error.

        So the contract is: real provider, tiny sample, nothing written.
        Three properties make it safe to run at any time —

        1. A THROWAWAY RunDB seeded with copies of the segments. The live
           run DB is never opened for writing, so a smoke run cannot mark
           pending strings accepted and quietly shrink the real batch.
        2. No `store.write`, so no artifact can satisfy a `derive()`
           check. A smoke run can never advance the job's stage.
        3. Failures are captured per locale, not raised. One locale with a
           bad glossary must not hide the verdict on the other three —
           which is the whole reason to smoke-test a multi-locale batch.

        Returns one result per locale; check `.ok` and read `.samples`.
        """
        intake = self._intake()
        wanted = locales or intake.target_locales
        unknown = [l for l in wanted if l not in intake.target_locales]
        if unknown:
            raise ValueError(
                f"not target locales of this job: {', '.join(unknown)} "
                f"(configured: {', '.join(intake.target_locales)})")
        return [self._smoke_locale(locale, provider_factory, size)
                for locale in wanted]

    def _smoke_locale(self, locale: str,
                      provider_factory: Optional[ProviderFactory],
                      size: int) -> SmokeResult:
        """One locale's pre-flight. Never raises — the error rides in the
        result so the remaining locales still get checked."""
        import time

        glossary = self._glossary(locale)
        # Report the glossary as the batch will see it, including "none".
        # An empty termbase makes "no terminology findings" meaningless,
        # and that ambiguity is exactly what a pre-flight exists to kill.
        result = SmokeResult(
            locale=locale, kind="translate", sampled=0, pending_total=0,
            ok=False, source_lang=self._intake().source_lang,
            target_lang=locale,
            glossary_terms=len(glossary.locked_map()) if glossary else 0,
            glossary_source=(f"t1:{glossary.game}" if glossary else "none"),
            style_brief=self._style_or_none() is not None)
        try:
            live = self._run_db(locale)
            refs = live.refs("pending")
            result.pending_total = len(refs)
            if not refs:
                result.warnings.append(
                    f"no pending segments for {locale} — nothing a batch "
                    f"would translate; run INGEST first")
                result.ok = True
                return result

            provider = (EchoProvider(locale) if provider_factory is None
                        else provider_factory(locale))
            result.provider = type(provider).__name__
            result.model = str(getattr(provider, "model", "") or "")
            if provider_factory is None:
                result.warnings.append(
                    "no provider factory: ran against EchoProvider, so "
                    "this proves the plumbing and NOT the prompts")

            sample = refs[:max(1, size)]
            scratch = self._smoke_db(locale, live, sample)
            started = time.monotonic()
            summary = self._smoke_translate(
                locale, provider, glossary, scratch,
                live=provider_factory is not None)
            result.elapsed_s = round(time.monotonic() - started, 2)
            result.sampled = len(sample)
            result.tokens_spent = summary.tokens_spent
            result.samples = [
                {"uid": row["uid"], "source": row["text"],
                 "target": row["target"] or "", "status": row["status"]}
                for row in scratch.all_segments()][:size]
            # An empty target from a real provider is a failure even when
            # the graph reports success: it means the batch would ship
            # blanks.
            blank = [x for x in result.samples if not x["target"].strip()]
            if blank and provider_factory is not None:
                result.warnings.append(
                    f"{len(blank)} of {len(result.samples)} sampled "
                    f"strings came back empty")
            result.ok = not blank or provider_factory is None
        except Exception as err:                # per-locale isolation
            result.error = f"{type(err).__name__}: {err}"
            result.ok = False
        return result

    def _smoke_db(self, locale: str, live: RunDB,
                  sample: List) -> RunDB:
        """A disposable RunDB holding copies of the sampled segments.

        The sample is COPIED rather than shared: `run_translate_stage`
        marks what it translates, and doing that to the live DB would
        consume the very strings the operator is about to batch.
        """
        path = self.store.smoke_db_path(locale)
        if path.exists():
            path.unlink()                      # each smoke run starts clean
        scratch = RunDB(path)
        uids = {ref.uid for ref in sample}
        scratch.seed([UniqueString(uid=row["uid"], text=row["text"],
                                   keys=list(row["keys"]))
                      for row in live.by_status("pending")
                      if row["uid"] in uids])
        return scratch

    def _smoke_translate(self, locale: str, provider: Provider,
                         glossary: Optional[Glossary], scratch: RunDB,
                         *, live: bool) -> "TranslateRunSummary":
        """The production translate path, pointed at the scratch DB.

        Config mirrors PRODUCTION, not PILOT: a pre-flight has to exercise
        the settings the batch will actually run under, so `samples` and
        the gate match production rather than the more thorough pilot.

        The one deviation is the critic, and only when there is no real
        provider: `EchoProvider` cannot produce a valid `Review`, so
        leaving the critic on made the no-provider path raise instead of
        reporting. `live=False` is a plumbing check by definition, so it
        runs `critic_mode="off"` — and `SmokeResult.warnings` says so,
        rather than letting a green result imply the prompts were tested.
        """
        intake = self._intake()
        cfg = TranslateConfig(
            game=intake.game, source_lang=intake.source_lang, locale=locale,
            kind="production", client_lang=intake.client_lang,
            dry_run=not live,
            critic_mode="flagged" if live else "off", samples=1,
            gate=self._gate_config(locale, glossary))
        ctx = StageContext(
            provider=provider, cfg=cfg, run_db=scratch,
            tm=TranslationMemory(self.store.tm_path()),
            glossary=glossary, style_brief=self._style_or_none(),
            observations=None, attempt=0)
        return run_translate_stage(ctx, f"{self.job_id}-smoke")

    def _provider(self, stage: Stage,
                  factory: Optional[ProviderFactory],
                  dry_run: bool) -> Provider:
        locale = stage.target or "xx"
        if dry_run or factory is None:
            return EchoProvider(locale)
        return factory(locale)

    # ---------------------------------------------------- stage handlers

    def _intake(self) -> IntakeBrief:
        return self.store.read(0, "intake", IntakeBrief)

    def _uniques(self) -> List[UniqueString]:
        batch = self.store.read(1, "uniques", SourceBatch)
        return [UniqueString(uid=r.key, text=r.text,
                             keys=(r.context or "").split("\x1f"))
                for r in batch.records]

    def _run_db(self, locale: str) -> RunDB:
        return RunDB(self.store.run_db_path(locale))

    def _tenant(self) -> TenantMemory:
        return TenantMemory(self.store.root, self.control["tenant_id"])

    def _observations(self) -> ObservationLog:
        """PLAN §3. Write-only: nothing in the pipeline reads this to make a
        decision, which is what makes Phase 1 unable to regress anything."""
        return ObservationLog(self.store.observations_path())

    def _style(self) -> StyleBrief:
        return self.store.read(2, "style_brief", StyleBrief)

    def _style_or_none(self) -> Optional[StyleBrief]:
        """The style brief when CONTEXT has run, else None.

        An EXTERNAL LQA audit enters the pipeline at S5 — it reviews
        translations somebody else produced, so it never runs INGEST or
        CONTEXT and no s2 artifact exists. `LQAContext.style_brief` is
        already Optional and the cascade handles None, so the hard read
        was the only thing making a legitimate entry point impossible.
        """
        try:
            return self._style()
        except ArtifactError:
            return None

    def _style_guide(self, locale: str):
        """The style guide for source → `locale`: the project's own, else
        the built-in starter guide without its mechanical checks
        (`style_defaults.without_checks`), else None."""
        from .project_paths import resolve_style_guide
        from .style_defaults import default_guide, without_checks
        cache = self.__dict__.setdefault("_style_guides", {})
        if locale not in cache:
            source_lang = self._intake().source_lang
            try:
                guide, _ = resolve_style_guide(
                    source_lang, locale,
                    start=self.store.root.resolve().parent)
            except Exception:                           # noqa: BLE001
                guide = None
            # The built-in starter guide steers and supplies morphology;
            # only a project's own guide brings mechanical checks.
            if guide is None or guide is default_guide(source_lang, locale):
                guide = without_checks(default_guide(source_lang, locale))
            cache[locale] = guide
        return cache[locale]

    def _gate_config(self, locale: str, glossary: Optional[Glossary] = ...
                     ) -> GateConfig:
        """THE gate configuration for `locale` (#168): every check in the
        job — translation's gate, LQA, a re-run, an external audit, TM
        reuse — builds from this, so a glossary term, its forms, variants
        and capitalization, and the style guide's mechanical rules and
        morphology mean the same thing everywhere. `glossary` saves a
        reload when the caller has it (None = no glossary)."""
        if glossary is ...:
            glossary = self._glossary(locale)
        return GateConfig(source_lang=self._intake().source_lang,
                          target_lang=locale,
                          style_guide=self._style_guide(locale),
                          **(glossary.gate_terms() if glossary else {}))

    def _glossary(self, locale: str) -> Optional[Glossary]:
        """Post-G1 merged view: frozen T1 wins over tenant T2 genre layer."""
        import json

        from .glossary_versions import frozen_path, latest_version
        intake = self._intake()
        # The NEWEST frozen version: v1 from G1, later ones from approved
        # post-editing glossary sessions (glossary_versions).
        version = latest_version(self.store.stage_dir(3), locale) or 1
        t1 = None
        path = frozen_path(self.store.stage_dir(3), locale, version)
        staged = self.store.stage_dir(3) / f"t1.{locale}.staged.json"
        if path.exists():
            t1 = json.loads(path.read_text(encoding="utf-8"))["payload"]
        elif staged.exists():
            # Pre-G1 fallback: the staged (human-reviewed, not yet frozen)
            # T1 — better than no glossary for pre-lock audits; G1 approval
            # replaces this with the frozen artifact.
            t1 = json.loads(staged.read_text(encoding="utf-8"))
        else:
            # Last fallback: the PROJECT's promoted termbase
            # (40-reference/glossary/). An EXTERNAL audit enters at S5 and
            # never runs ASSET, so it has no s3 artifact — and without
            # this it ran with zero locked terms, silently finding no
            # terminology defects at all. That is the check a
            # glossary-driven client cares about most, so finding nothing
            # looks like a clean bill of health rather than a check that
            # never ran.
            from .project_paths import resolve_glossary
            promoted, _notes = resolve_glossary(
                start=self.store.root.resolve().parent, locale=locale)
            if promoted is not None and promoted.exists():
                payload = json.loads(promoted.read_text(encoding="utf-8"))
                # Accept both the envelope and the bare T1 shape: a
                # promoted file is written bare, an artifact is wrapped.
                t1 = payload.get("payload", payload)
        t2 = {}
        for genre in intake.genre:
            t2.update(self._tenant().genre_glossary(genre, locale))
        if t1 is None and not t2:
            return None
        return Glossary.from_layers(
            intake.game, locale,
            t1={"terms": (t1 or {}).get("terms", {}),
                "forbidden": (t1 or {}).get("forbidden", [])},
            t2=t2, asset_version=version)

    def _do_intake(self, stage: Stage, provider: Provider,
                   dry_run: bool) -> None:
        report, fingerprint = run_market_analysis(provider, self._intake(),
                                                  dry_run=dry_run)
        self.store.write(0, "market_report", report,
                         produced_by="agent:market-analyst@1",
                         model_fingerprint=fingerprint)

    def _adapter_fallback(self, provider: Provider, dry_run: bool):
        """Unknown format ⇒ the Adapter-Writer generates a converter that
        runs ONLY inside the sandbox; only schema-validated stdout crosses
        back (codegen.py). The script is stored as an artifact and reused
        deterministically on later ingests of the same layout."""
        from . import intake_agent
        from .codegen import AdapterRecord, adapter_name, run_adapter

        from . import intake_review

        def fallback(path: Path):
            # Keyed by LAYOUT, not suffix: two different unknown .xlsx
            # layouts in one job each get their own script (#55).
            name = adapter_name(path)
            stored = (self.store.read(1, name, AdapterRecord)
                      if self.store.exists(1, name) else None)
            intake = self._intake()
            if stored is not None and stored.checks is None:
                # written before #63: stdlib only, shape-checked
                return run_adapter(stored.script, path)
            confirm = intake_review.required(self)
            if stored is None:
                # the client's confirmed script for this layout (#64)
                adopted = intake_review.adopt(self, path)
                if adopted:
                    return adopted[1]
            if confirm and intake_review.state(stored) != "confirmed":
                # #64: a web job's intake script is confirmed on the
                # Sources page before ingest; never written or used here
                # unseen.
                raise ValueError(
                    f"{path.name}: "
                    + ("its intake script is not confirmed yet"
                       if stored else "it has no confirmed intake script")
                    + " — open Source files, check what the script reads "
                      "and confirm it")
            if stored is not None:
                # written by the intake loop: re-run with the same
                # packages and the same semantic checks; a file of this
                # layout it no longer reads correctly gets it revised
                try:
                    records, report = intake_agent.test_script(
                        stored.script, path, intake.source_lang)
                    if report.passed:
                        return records
                except ValueError:
                    pass
                if confirm:
                    raise ValueError(
                        f"{path.name}: the confirmed intake script no longer "
                        f"reads this file correctly — read it with AI again "
                        f"on Source files and confirm the new script")
            if dry_run:
                raise ValueError(
                    f"unsupported format {path.suffix!r} and dry-run cannot "
                    f"write an intake script — run without --dry-run once, "
                    f"or convert the file to .json/.po")
            result = intake_agent.write_adapter(
                provider, path, source_lang=intake.source_lang,
                targets=list(intake.target_locales), game=intake.game,
                instruction=intake.notes or "", root=self.store.root,
                tenant=self.control.get("tenant_id") or "default",
                start_from=stored.script if stored is not None else None)
            self.store.write(1, name, result.record,
                             produced_by="agent:intake@2",
                             model_fingerprint=result.fingerprint)
            return result.records
        return fallback

    def _bilingual_fallback(self, provider: Provider, dry_run: bool):
        """The same contract for TRANSLATION PAIRS (key, source, target).

        A bilingual xlsx/csv previously had no path in at all, while the
        identical file as a source was handled — so a client sending
        translations for review was blocked by an asymmetry rather than a
        decision. Stored under a distinct artifact name: an adapter that
        extracts one text column is not the one that extracts two.
        """
        from . import pair_reader
        from .codegen import AdapterRecord

        def fallback(paths, *, context: str = "", cache_key: str = "",
                     regenerate: bool = False,
                     source_lang: Optional[str] = None,
                     target_lang: Optional[str] = None):
            """`paths` is the WHOLE file set for one locale, not one file.

            Passing files one at a time is what produced unusable output:
            shown only `Game_ja.xlsx`, an adapter can find a single text
            column and nothing to pair it with, so it emitted Japanese as
            `source` with an empty `target` — correctly shaped, useless,
            and silent. The layout is only legible when the adapter sees
            the source export and the target export together.
            """
            files = ([Path(paths)] if isinstance(paths, (str, Path))
                     else [Path(p) for p in paths])
            # Keyed by the SET of suffixes and how many files: a two-file
            # pairing adapter is not the one-file column-splitter, and
            # reusing either for the other would silently misread a drop.
            tag = "-".join(sorted({p.suffix.replace('.', '_')
                                   for p in files}))
            # `cache_key` carries the COLUMNS. Without it the key was
            # suffix + file count while the generated script hardcodes one
            # language's column — so the adapter written for 日本語 was
            # reused for 繁體中文, returned Japanese, the column guard
            # refused, and every retry hit the same cached script. An
            # unrecoverable dead end that looked like a model failure.
            suffix_tag = f"_{cache_key}" if cache_key else ""
            name = (f"bilingual_adapter{tag}_x{len(files)}{suffix_tag}")
            # `regenerate` discards a stored adapter that produced wrong
            # output: re-running it could only fail the same way, and
            # before this the caller had no way to recover from a bad
            # cached script except deleting the artifact by hand.
            stored = (self.store.read(1, name, AdapterRecord).script
                      if self.store.exists(1, name) and not regenerate
                      else None)
            if dry_run and stored is None:
                raise ValueError(
                    f"unsupported format {files[0].suffix!r} and dry-run "
                    f"cannot generate an adapter — run without --dry-run "
                    f"once, or convert the file to .po")
            # #101: the checked read-file loop. A stored script is reused
            # while it still passes the pair checks on these files, and
            # revised (not trusted) when it no longer does.
            result = pair_reader.read_pairs(
                None if dry_run else provider, files,
                source_lang=source_lang, target_lang=target_lang,
                context=context, start_from=stored, root=self.store.root,
                tenant=self.control.get("tenant_id") or "default")
            if result.record.attempts:
                self.store.write(1, name, result.record,
                                 produced_by="agent:pairs-reader@2",
                                 model_fingerprint=result.fingerprint)
            return result.output
        return fallback

    def _do_ingest(self, stage: Stage, provider: Provider,
                   dry_run: bool) -> None:
        from . import drop_apply, drops
        ready = drop_apply.ready(self)
        if ready is not None and self.store.exists(1, "strings"):
            drop_apply.apply(self, ready,
                             by=drops.review(self, ready).decided_by)
            return
        files = [Path(p) for p in self.control["source_files"]]
        records, uniques, report = run_ingest(
            files, fallback=self._adapter_fallback(provider, dry_run),
            mappings=self.control.get("source_mappings") or {},
            source_lang=self._intake().source_lang)
        self.store.write(1, "strings", SourceBatch(records=records),
                         produced_by="code:ingest@1")
        # uniques ride in a SourceBatch: uid->key, keys packed in context.
        from .schemas import SourceString
        packed = SourceBatch(records=[
            SourceString(key=u.uid, text=u.text,
                         context="\x1f".join(u.keys)) for u in uniques])
        self.store.write(1, "uniques", packed, produced_by="code:ingest@1")
        self.store.write(1, "ingest_report", report,
                         produced_by="code:ingest@1")

    def source_review_enabled(self) -> bool:
        return bool((self.control.get("source_review") or {}).get("enabled"))

    def _uniques_with_context(self) -> List[UniqueString]:
        """Unique strings with their first key's context (a .po's `#:`
        engine path). The packed uniques artifact reuses `context` for the
        key list, so without this the location rules never saw a path."""
        records = self.store.read(1, "strings", SourceBatch).records
        context: Dict[str, str] = {}
        for record in records:
            if record.context and record.key not in context:
                context[record.key] = record.context
        return [u.model_copy(update={"context": next(
                    (context[k] for k in u.keys if k in context), None)})
                for u in self._uniques()]

    def _do_context(self, stage: Stage, provider: Provider,
                    dry_run: bool) -> None:
        rnd = self._round()
        if (rnd and not rnd.get("classified")
                and self.store.exists(2, "style_brief")):
            from . import drop_apply
            drop_apply.classify(self, None if dry_run else provider)
            return
        if self.store.exists(2, "style_brief"):
            # Classification is done; only the review report is missing
            # (a job that opted into the review after CONTEXT ran).
            from .source_analysis import refresh_report
            refresh_report(self)
            return
        intake = self._intake()
        uniques = self._uniques_with_context()
        # Every locale's run DB is seeded here; domain labels change
        # behavior downstream (prompts, MTPE routing, test plans).
        run_dbs = [self._run_db(locale) for locale in intake.target_locales]
        for run_db in run_dbs:
            run_db.seed(uniques)
        cfg = ContextConfig(game=intake.game, source_lang=intake.source_lang,
                            target_locales=intake.target_locales,
                            dry_run=dry_run)
        brief, labels, fingerprints = run_context_stage(
            provider, cfg, uniques, run_dbs[0])
        for run_db in run_dbs[1:]:
            for item in labels.items:
                run_db.label(item.key, item.domain, item.confidence)
        self.store.write(2, "style_brief", brief,
                         produced_by="agent:context-analyst@1",
                         model_fingerprint=fingerprints["style"])
        self.store.write(2, "domain_labels", labels,
                         produced_by=("agent:domain-classifier@1"
                                      if fingerprints["classify"]
                                      else "code:classify-rules@0"),
                         model_fingerprint=fingerprints["classify"])
        if self.source_review_enabled():
            from .source_analysis import refresh_report
            refresh_report(self)
        # #172: problems in the source itself, suggested for the client's
        # query sheet (rules only on a dry run)
        from .source_checks import run_for_job
        run_for_job(self, None if dry_run else provider)

    def _do_asset(self, stage: Stage, provider: Provider,
                  dry_run: bool) -> None:
        from . import drop_apply
        intake = self._intake()
        uniques = self._uniques()
        fresh = drop_apply.new_uids(self)
        if not self.store.exists(3, "glossary_delta"):
            cfg = AssetConfig(game=intake.game,
                              source_lang=intake.source_lang,
                              target_locales=intake.target_locales,
                              genre=", ".join(intake.genre),
                              dry_run=dry_run)
            # Decided terms, with their renderings: the terminologist
            # neither re-extracts them nor proposes rival translations, and
            # a longer term containing one uses its rendering (#143).
            known: Dict[str, Dict[str, str]] = {}
            refs = self.references()
            for loc in intake.target_locales:
                if fresh is not None:
                    # #125: terms of the new strings only; the locked ones
                    # are known and carried over
                    for term, entry in drop_apply.carried_terms(
                            self, loc).items():
                        known.setdefault(term, {})[loc] = \
                            entry.get("translation") or ""
                for term, (_, entry) in refs.glossary_terms(loc).items():
                    known.setdefault(term, {})[loc] = entry["translation"]
                # The glossary this client approved for the game before
                # (#166): decided terms, not to be proposed again.
                remembered = glossary_memory.recall(self, loc) or {}
                for term, entry in (remembered.get("terms") or {}).items():
                    if entry.get("translation"):
                        known.setdefault(term, {}).setdefault(
                            loc, entry["translation"])
            if fresh is not None:
                uniques = [u for u in uniques if u.uid in fresh]
            delta, fingerprint = ((GlossaryDelta(), None)
                                  if fresh is not None and not uniques
                                  else run_asset_stage(
                                      provider, cfg, uniques,
                                      known_terms=known or None,
                                      domains=self._string_types()))
            self.store.write(3, "glossary_delta", delta,
                             produced_by="agent:terminologist@1",
                             model_fingerprint=fingerprint)
            return
        delta = self.store.read(3, "glossary_delta", GlossaryDelta)
        locale = stage.target
        t1 = build_t1_from_delta(delta, locale)
        if fresh is not None:
            # the locked glossary wins over a proposal for the same term
            t1 = {**t1, **drop_apply.carried_terms(self, locale)}
        # The glossary this client approved for the game in an earlier job
        # (#166) comes in over extraction...
        remembered = glossary_memory.recall(self, locale)
        t1, recalled = glossary_memory.merge(t1, remembered)
        with_memory = dict(t1)
        # ...and the client's own glossary files (#59) over both, as locked
        # T1 terms, so a person sees them at G1. A glossary built from
        # scratch takes EVERY file, even one marked applied: there is no G1
        # edit to protect, and after a rewind the mark is stale, so a
        # skipped file would silently lose its locked terms. A new source
        # version carries the approved glossary, edits included, so only
        # files not merged yet come in over it.
        t1, merged = references.merge_terms(t1, self.references(), locale,
                                            only_new=fresh is not None)
        t1, case_notes = merge_case_variants(t1)
        report = self._with_client_conflicts(
            health_check(t1, locale, [u.text for u in uniques]), locale,
            case_notes)
        if recalled:
            from .schemas import HealthIssue
            report.warnings.append(HealthIssue(
                check="glossary_memory", term="",
                message=(f"{recalled} term(s) come from the glossary approved "
                         f"for {self._intake().game!r} in job "
                         f"{remembered.get('job_id')} (version "
                         f"{remembered.get('version')}); they are tagged "
                         f"'{glossary_memory.tag(remembered)}'.")))
            for d in glossary_memory.disagreements(with_memory, t1):
                report.warnings.append(HealthIssue(
                    check="glossary_memory_conflict", term=d["term"],
                    message=(f"{d['term']!r} was approved as "
                             f"{d['remembered']!r} ({d['from']}); the client "
                             f"file {d['file']} now says {d['now']!r}, which "
                             f"is staged. Decide at G1.")))
        import json
        staged = self.store.stage_dir(3) / f"t1.{locale}.staged.json"
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text(json.dumps(self._staged_payload(t1, locale),
                                     ensure_ascii=False, indent=2),
                          encoding="utf-8")
        self.store.write(3, f"health.{locale}", report,
                         produced_by="code:health-check@1")
        refs = self.references()
        for name in merged:
            refs.mark_applied(name, [locale])
        self._write_glossary_tables()

    # ------------------------------------------------- reference files

    def _staged_payload(self, terms: Dict[str, dict], locale: str,
                        base: Optional[dict] = None) -> dict:
        """A staged/frozen glossary: its terms, and the renderings the
        client's glossaries forbid in this locale (#143)."""
        from .glossary_files import forbidden
        banned = [{k: f[k] for k in ("term", "text", "file", "note")
                   if f.get(k)} for f in forbidden(self.references(), locale)]
        out = {**(base or {}), "terms": terms}
        if banned:
            out["forbidden"] = banned
        else:
            out.pop("forbidden", None)
        return out

    def _with_client_conflicts(self, report, locale: str,
                               case_notes: Optional[List[dict]] = None):
        """G1 health warnings for terms two client glossaries translate
        differently (#143): the newer file's is staged, a person decides.
        Also the capitalization variants merged into one term (#166)."""
        from .glossary_files import conflicts
        from .schemas import HealthIssue
        for note in case_notes or []:
            kept, dropped = note["kept"], note["dropped"]
            how = ("the locked one is kept" if note["reason"]
                   == "locked over preferred" else
                   "the first is kept until you decide at G1")
            report.warnings.append(HealthIssue(
                check="case_variant", term=note["term"],
                message=(f"{note['term']!r} → {kept.get('translation')!r} "
                         f"and {note['dropped_term']!r} → "
                         f"{dropped.get('translation')!r} are one term in "
                         f"different capitalization; {how}. Mark it "
                         f"\"force capitalization\" if its case matters.")))
        for c in conflicts(self.references(), locale):
            options = "; ".join(f"{r['file']}: {r['translation']}"
                                for r in c["renderings"])
            report.warnings.append(HealthIssue(
                check="client_conflict", term=c["term"],
                message=(f"client glossaries disagree on {c['term']!r} "
                         f"({options}); {c['used']}'s is in the glossary "
                         f"until you decide at G1")))
        return report

    def references(self) -> "references.References":
        """The client's reference files for this job (#59)."""
        intake = self._intake()
        return references.References(self.store.job_dir,
                                     source_lang=intake.source_lang,
                                     locales=intake.target_locales)

    def apply_reference_glossaries(self, *, removed: Optional[str] = None
                                   ) -> Dict[str, int]:
        """Bring the staged glossaries in line with the glossary
        references, before G1. `removed` is the file just taken away: its
        terms leave the staged glossary too. Locales not staged yet are
        left alone — ASSET merges them when it stages them. Returns, per
        locale changed, how many client terms it now holds."""
        import json
        if self.approved("G1"):
            raise ValueError("G1 is approved, so the glossary is locked")
        refs = self.references()
        s3 = self.store.stage_dir(3)
        corpus = None
        changed: Dict[str, int] = {}
        for locale in self._intake().target_locales:
            staged = s3 / f"t1.{locale}.staged.json"
            if not staged.exists():
                continue
            current = json.loads(staged.read_text(encoding="utf-8"))
            t1 = current.get("terms", {})
            before = dict(t1)
            if removed:
                t1 = references.drop_terms_from(t1, removed)
            t1, merged = references.merge_terms(t1, refs, locale)
            t1, case_notes = merge_case_variants(t1)
            payload = self._staged_payload(t1, locale, current)
            if t1 == before and payload == current:
                continue
            staged.write_text(json.dumps(payload, ensure_ascii=False,
                                         indent=2), encoding="utf-8")
            if corpus is None:
                corpus = [u.text for u in self._uniques()]
            self.store.write(3, f"health.{locale}",
                             self._with_client_conflicts(
                                 health_check(t1, locale, corpus), locale,
                                 case_notes),
                             produced_by="code:health-check@1")
            for name in merged:
                refs.mark_applied(name, [locale])
            changed[locale] = sum(1 for v in t1.values() if str(
                v.get("source", "")).startswith("client glossary "))
        if changed:
            self._write_glossary_tables()
        return changed

    def load_reference_tm(self) -> int:
        """Replace the job's client TM pairs with the TM files' (#142:
        read like source files, every format). They serve as examples and
        for consistency; reuse goes through `tm_files.apply`, which
        follows each file's trust level."""
        from . import tm_files
        tm = TranslationMemory(self.store.tm_path())
        tm.clear_origin(references.CLIENT_ORIGIN)
        n = 0
        for locale, pairs in tm_files.pairs_for_memory(self).items():
            for pair in pairs:
                tm.store(pair["source"], pair["target"], locale,
                         origin=references.CLIENT_ORIGIN,
                         trust=pair.get("trust"), clash=pair.get("clash"))
                n += 1
        return n

    # ------------------------------------------------- glossary tables

    def _write_glossary_tables(self) -> List[Path]:
        """(Re)write the human-facing glossary tables that apply now: the
        review workbook while G1 is open, the locked table once it is
        approved. Best effort — a spreadsheet failure must never stop the
        pipeline, whose source of truth is the JSON."""
        from . import glossary_table as gt
        written: List[Path] = []
        try:
            intake = self._intake()
            locales = intake.target_locales
            s3 = self.store.stage_dir(3)
            if self.approved("G1"):
                frozen = gt.load_frozen(s3, locales)
                if any(frozen.values()):
                    written.append(gt.write_locked_xlsx(
                        s3 / gt.LOCKED_FILE, frozen, locales,
                        game=intake.game))
            elif (self.store.exists(3, "glossary_delta") and all(
                    (s3 / f"t1.{loc}.staged.json").exists()
                    for loc in locales)):
                delta = self.store.read(3, "glossary_delta", GlossaryDelta)
                rows = gt.build_review_rows(
                    delta, gt.load_staged(s3, locales), locales)
                written.append(gt.write_review_xlsx(
                    s3 / gt.REVIEW_FILE, rows, locales, game=intake.game))
        except Exception:                              # noqa: BLE001
            log.exception("glossary table generation failed for %s",
                          self.job_id)
        return written

    def import_glossary_review(self, path: Path, *, by: str) -> dict:
        """Apply a filled-in review workbook to the staged glossaries.

        Only before G1: after it the glossary is frozen, and changes go
        through re-opening G1. All or nothing — `glossary_table.ReviewError`
        lists every problem and nothing is written. On success the staged
        JSON is rewritten, the health check re-runs (its blockers keep G1
        shut, as for any glossary), the upload and a change record are
        kept, and the review workbook is regenerated."""
        import json
        import shutil

        from . import glossary_table as gt
        if self.approved("G1"):
            raise ValueError("G1 is approved, so the glossary is locked; "
                             "re-open G1 to change it")
        intake = self._intake()
        locales = intake.target_locales
        s3 = self.store.stage_dir(3)
        if not all((s3 / f"t1.{loc}.staged.json").exists()
                   for loc in locales):
            raise ValueError("the glossary is not ready for review yet")

        rows = gt.parse_review_xlsx(Path(path), locales)
        new_staged, summary = gt.apply_review(
            rows, gt.load_staged(s3, locales), locales)

        corpus = [u.text for u in self._uniques()]
        blockers = {}
        for locale in locales:
            # Not `path`: that is the uploaded workbook, archived below.
            staged_path = s3 / f"t1.{locale}.staged.json"
            # Rebuilt around the new terms: what the table does not show
            # (the client's forbidden renderings) is kept (#168).
            current = json.loads(staged_path.read_text(encoding="utf-8"))
            staged_path.write_text(json.dumps(
                self._staged_payload(new_staged[locale], locale, current),
                ensure_ascii=False, indent=2), encoding="utf-8")
            report = health_check(new_staged[locale], locale, corpus)
            self.store.write(3, f"health.{locale}", report,
                             produced_by="code:health-check@1")
            if report.blockers:
                blockers[locale] = [b.message for b in report.blockers]

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        record_dir = self.store.job_dir / "glossary-imports"
        record_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, record_dir / f"{stamp}.xlsx")
        record = {"at": stamp, "by": by, **summary.to_dict(),
                  "blockers": blockers}
        (record_dir / f"{stamp}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        self._write_glossary_tables()
        return record

    def _freeze_glossaries(self, by: Optional[str] = None) -> None:
        """G1 side effect: the staged T1 becomes the frozen, versioned
        asset. Nothing in this package writes to it afterwards — post-G1
        changes travel through AuditedFixRequest re-opening G1."""
        import json

        from .glossary_versions import frozen_path, latest_version
        intake = self._intake()
        refs = self.references()
        rnd = self._round()
        for locale in intake.target_locales:
            staged = self.store.stage_dir(3) / f"t1.{locale}.staged.json"
            # #125: a later version of the sources locks the next version
            version = (latest_version(self.store.stage_dir(3), locale) + 1
                       if rnd else 1)
            frozen = frozen_path(self.store.stage_dir(3), locale, version)
            payload = (json.loads(staged.read_text(encoding="utf-8"))
                       if staged.exists() else {"terms": {}})
            # A glossary reference that arrived while ASSET was running
            # (and so was never merged into this locale) still lands
            # before the freeze. Files already merged are skipped, so a
            # person's edit at G1 stands.
            terms, merged = references.merge_terms(
                payload.get("terms", {}), refs, locale)
            if merged:
                payload = {**payload, "terms": terms}
                for name in merged:
                    refs.mark_applied(name, [locale])
            # Forbidden renderings freeze with the terms (#143).
            payload = self._staged_payload(payload.get("terms", {}), locale,
                                           payload)
            frozen.write_text(json.dumps(
                {"schema": "GlossaryT1", "asset_version": version,
                 "frozen_at_gate": "G1", "payload": payload,
                 **({"source_version": rnd["n"]} if rnd else {})},
                ensure_ascii=False, indent=2), encoding="utf-8")
            # Approved: kept for this client's next job of the game (#166).
            glossary_memory.remember(self, locale, payload, version)
            from . import glossary_log
            glossary_log.append(
                self, "version_frozen", by=by, locale=locale,
                version=f"v{version}", terms=len(payload.get("terms", {})),
                source_version=rnd["n"] if rnd else None)
        self._write_glossary_tables()

    def _do_translate(self, stage: Stage, provider: Provider,
                      dry_run: bool) -> None:
        intake = self._intake()
        locale = stage.target
        kind = "pilot" if stage.phase == "PILOT" else "production"
        run_db = self._run_db(locale)
        glossary = self._glossary(locale)
        gate_cfg = self._gate_config(locale, glossary)
        cfg = TranslateConfig(
            game=intake.game, source_lang=intake.source_lang, locale=locale,
            kind=kind, gate=gate_cfg, client_lang=intake.client_lang,
            dry_run=dry_run,
            # Pilot: critic on everything + best-of-2 sampling; production
            # ratchets with critic on flagged strings only.
            critic_mode="off" if dry_run else ("all" if kind == "pilot"
                                               else "flagged"),
            samples=2 if (kind == "pilot" and not dry_run) else 1)
        attempt = self.store.latest_attempt(4) or self.store.new_attempt(4)
        from .source_issues import client_notes
        ctx = StageContext(provider=provider, cfg=cfg, run_db=run_db,
                           tm=TranslationMemory(self.store.tm_path()),
                           glossary=glossary, style_brief=self._style(),
                           observations=self._observations(),
                           attempt=attempt,
                           # #173: the client's answers about the source
                           source_notes=client_notes(self) or None)
        limit = self.control["pilot_size"] if kind == "pilot" else None
        # Translations the client's files already hold, when the operator
        # chose to review them (#64): only what they leave empty is
        # translated, and LQA checks them all.
        from .existing_translations import import_into
        import_into(self, locale)
        # The client's earlier translations (#142), each file at its trust
        # level: locked and reused strings skip the AI, post-edit ones are
        # drafts for a person; a match that breaks the glossary is not used.
        from . import tm_files
        tm_files.apply(self, locale)
        summary = run_translate_stage(ctx, self.job_id, limit=limit)
        self.store.write(4, f"run_summary.{kind}.{locale}", summary,
                         produced_by="code:translate-graph@1",
                         attempt=attempt)
        if kind == "pilot" and not dry_run:
            # What G2's reviewer reads: the pilot's strings, not counts
            from . import pilot_review
            pilot_review.write(self)

    def _do_lqa(self, stage: Stage, provider: Provider,
                dry_run: bool) -> None:
        intake = self._intake()
        locale = stage.target
        glossary = self._glossary(locale)
        cfg = LQAConfig(game=intake.game, source_lang=intake.source_lang,
                        locale=locale, deterministic_only=dry_run,
                        client_lang=intake.client_lang,
                        gate=self._gate_config(locale, glossary))
        from . import drop_apply
        work = drop_apply.work_uids(self)
        if work is not None:
            # #125: the strings of this version that are new, changed or
            # back; the rest were reviewed with their version
            from dataclasses import replace
            cfg = replace(cfg, uids=work)
        ctx = LQAContext(provider=None if dry_run else provider, cfg=cfg,
                         run_db=self._run_db(locale),
                         tm=TranslationMemory(self.store.tm_path()),
                         glossary=glossary, style_brief=self._style(),
                         tenant=self._tenant(),
                         rules=lqa_rules.active(self, locale))
        report = run_lqa_stage(ctx, self.job_id)
        attempt = self.store.latest_attempt(5) or self.store.new_attempt(5)
        self.store.write(5, f"lqa_report.{locale}", report,
                         produced_by="code:lqa-cascade@1", attempt=attempt)
        from .graphs.lqa import record_coverage
        record_coverage(ctx.run_db, cfg, report, attempt)

    def _do_flagged(self, stage: Stage, provider: Provider,
                    dry_run: bool) -> None:
        locale = stage.target
        items = assemble_mtpe_queue(self._run_db(locale), locale)
        self.store.write(4, f"mtpe_queue.{locale}",
                         MTPEQueue(locale=locale, items=items),
                         produced_by="code:flagged-assembler@1")

    def _absorb_flagged(self) -> None:
        """G3 side effect (v0 simplification): approving G3 asserts the
        human worked the queue — post-edited targets should be written back
        before approval (approved post-editing sessions do it, stage 6).
        Remaining flagged/mtpe rows are accepted as-is; the TM gets them as
        `human` only when a person demonstrably changed them, else
        `machine`.

        This also records the per-string G3 verdict into the observation log
        (PLAN §3, §5.6). The verdict is DERIVED, not asked for: if the
        target at approval time differs from what S4 produced, a human
        changed it, and that is an overturn of our own gate's judgment. The
        derivation is deliberately conservative — see `_g3_verdict`.
        """
        intake = self._intake()
        tm = TranslationMemory(self.store.tm_path())
        observations = self._observations()
        for locale in intake.target_locales:
            run_db = self._run_db(locale)
            for row in run_db.by_status("flagged", "mtpe"):
                verdict, text = self._g3_verdict(observations, row, locale)
                if row["target"]:
                    # `human` only for what a person demonstrably changed.
                    # A bulk approval of an untouched MT string is not a
                    # human translation, and labelling it one made TM
                    # "human" matches look trustworthy when they were not.
                    # (Strings confirmed in post-editing were already
                    # written as human by apply_post_edits.)
                    tm.store(row["text"], row["target"], locale,
                             origin="human" if verdict == G3_EDITED
                             else "machine")
                if verdict is not None:
                    observations.record_g3(row["uid"], locale, verdict, text)
                # An untouched string keeps its routing reason; one with no
                # reason is marked as approved at G3 — not "post-edited",
                # which now means confirmed by a person in post-editing.
                run_db.record(row["uid"], status="accepted",
                              resolution=row["resolution"] or "g3-approved")

    @staticmethod
    def _g3_verdict(observations: ObservationLog, row: dict,
                    locale: str) -> tuple[Optional[str], Optional[str]]:
        """What the human decided about one string in one locale, or
        (None, None) when the log cannot honestly tell.

        A row is `edited` when the approved target differs from the best
        candidate S4 recorded, `accepted` when it is unchanged. Silence is
        the third outcome and it is important: this v0 gate approves in
        bulk, so "the operator did not touch this string" is NOT evidence
        of agreement when there is no observation to compare against. A
        fabricated `accepted` would be worse than no data — it would look
        like human endorsement to every later utility estimate (PLAN §5.6).

        `locale` is required for the same reason `record_g3` requires it:
        `row["uid"]` hashes the source string, so it matches every locale.
        Without it, the diff below could compare a Korean approval against
        a Japanese candidate and call the result an edit.
        """
        prior = observations.for_uid(row["uid"], locale)
        if not prior:
            return None, None
        # The last candidate the RATCHET kept is what S4 handed to the
        # reviewer. Note these are ratchet verdicts (ACCEPTED/FIRST), not
        # G3 verdicts — the two vocabularies share the string "accepted"
        # and must not be confused: one is our gate's opinion, the other
        # is the human's, and telling them apart is the entire point.
        final = next((o for o in reversed(prior)
                      if o["verdict"] in (ACCEPTED, FIRST)), None)
        if final is None or not row["target"]:
            return None, None
        return ((G3_ACCEPTED, None) if row["target"] == final["target"]
                else (G3_EDITED, row["target"]))

    # ------------------------------------- post-editing write-back (stage 6)

    def _glossary_version(self) -> int:
        from .glossary_versions import latest_version
        return max([latest_version(self.store.stage_dir(3), loc)
                    for loc in self._intake().target_locales] or [1]) or 1

    def _post_edit_progress(self, locales: List[str]) -> Optional[str]:
        """'zh: 12 of 40 MTPE strings post-edited' for the G3 panel, or
        None when nothing has been post-edited yet."""
        from . import drop_apply
        # #125: in a later version, only its own strings; those
        # post-edited with an earlier version are done
        work = drop_apply.work_uids(self)
        parts = []
        for locale in locales:
            if not self.store.run_db_path(locale).exists():
                continue
            run_db = self._run_db(locale)
            done = sum(1 for r in run_db.by_status("accepted")
                       if r["resolution"] == POST_EDITED
                       and (work is None or r["uid"] in work))
            if done:
                left = len(run_db.by_status("flagged", "mtpe"))
                parts.append(f"{locale}: {done} of {done + left} MTPE strings "
                             f"post-edited")
        return "; ".join(parts) or None

    def apply_post_edits(self, locale: str, edits: List[dict], *, by: str,
                         session_id: str) -> dict:
        """Write an APPROVED post-editing session back into the job.

        `edits`: one dict per decided segment — uid, status (confirmed |
        rejected), target, and `snapshot`: the job's target when the
        session was created.

        - confirmed → the job's target, status accepted / resolution
          `post-edited`, the TM as a `human` pair, and the G3 verdict
          (accepted / edited vs. what S4 produced) — exactly what G3 itself
          records, so no training signal is lost by deciding earlier.
        - rejected → untouched: it stays in the G3 queue for the reviewer.
        - a string whose job target changed after the snapshot (e.g. the
          pipeline re-translated it) is SKIPPED and reported, never
          overwritten.
        - if delivery files already exist they are re-emitted, with a
          changelog line, so they never disagree with the job.
        Idempotent: applying the same session twice changes nothing more.
        """
        if locale not in self._intake().target_locales:
            raise ValueError(f"{locale!r} is not a target locale of this job")
        run_db = self._run_db(locale)
        tm = TranslationMemory(self.store.tm_path())
        observations = self._observations()
        result = {"applied": 0, "unchanged": 0, "rejected": 0, "skipped": []}
        for edit in edits:
            uid, status = edit["uid"], edit["status"]
            if status == "rejected":
                result["rejected"] += 1
                continue
            if status != "confirmed":
                continue
            row = run_db.get(uid)
            target = edit["target"]
            if row is None:
                result["skipped"].append({"uid": uid, "reason": "not in the job"})
                continue
            if row["target"] == target and row["status"] == "accepted" \
                    and row["resolution"] == POST_EDITED:
                result["unchanged"] += 1
                continue
            if (row["target"] or "") not in (edit.get("snapshot") or "", target):
                result["skipped"].append({
                    "uid": uid, "reason": "changed in the job after the "
                    "session started", "job_target": row["target"]})
                continue
            run_db.record(uid, status="accepted", target=target,
                          resolution=POST_EDITED,
                          findings=row["findings"])
            tm.store(row["text"], target, locale, origin="human")
            verdict, text = self._g3_verdict(
                observations, {**row, "target": target}, locale)
            if verdict is not None:
                observations.record_g3(uid, locale, verdict, text)
            result["applied"] += 1
        result["redelivered"] = (self._redeliver(
            locale, f"post-edit session {session_id} applied to {locale} by "
                    f"{by} ({result['applied']} strings)")
            if result["applied"] else False)
        if result["applied"]:
            # Post-edited text is new text: LQA must see it before G3.
            self._post_edit_lqa_due(locale, session_id, result["applied"])
        self._record_write_back("sentences", locale, session_id, by, result)
        return result

    # ---------------------------------------- LQA after post-editing

    def _post_edit_lqa_path(self):
        return self.store.job_dir / POST_EDIT_LQA_FILE

    def _post_edit_lqa_state(self) -> Dict[str, dict]:
        import json
        path = self._post_edit_lqa_path()
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return {}

    def _save_post_edit_lqa_state(self, state: Dict[str, dict]) -> None:
        import json
        path = self._post_edit_lqa_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(path)

    def _post_edit_lqa_due(self, locale: str, session_id: str,
                           applied: int) -> None:
        state = self._post_edit_lqa_state()
        state[locale] = {
            "written_back_at": datetime.now(timezone.utc).isoformat(
                timespec="seconds"),
            "session_id": session_id, "applied": applied,
            "reviewed_at": None, "attempt": None}
        self._save_post_edit_lqa_state(state)

    def post_edit_lqa_pending(self) -> Dict[str, dict]:
        """Locales whose post-edited text no LQA run has reviewed since
        it was written back."""
        return {locale: info for locale, info
                in self._post_edit_lqa_state().items()
                if not info.get("reviewed_at")}

    def post_edit_lqa_done(self, locale: str, attempt: int) -> None:
        """Called when an LQA run covered this locale's post-edited text."""
        state = self._post_edit_lqa_state()
        if locale in state:
            state[locale] = {**state[locale], "attempt": attempt,
                             "reviewed_at": datetime.now(timezone.utc)
                             .isoformat(timespec="seconds")}
            self._save_post_edit_lqa_state(state)

    def _string_types(self) -> Optional[Dict[str, str]]:
        """uid → string type (ui, dialogue, …) once CONTEXT labelled them."""
        if not self.store.exists(2, "domain_labels"):
            return None
        labels = self.store.read(2, "domain_labels", DomainLabels)
        return {i.key: i.domain.value for i in labels.items}

    def unclassified_share(self) -> float:
        """Share of strings never classified (fallback labels)."""
        if not self.store.exists(2, "domain_labels"):
            return 0.0
        labels = self.store.read(2, "domain_labels", DomainLabels)
        if not labels.items:
            return 0.0
        return sum(1 for i in labels.items
                   if i.source == "fallback"
                   or (i.source is None and i.confidence <= 0.5)
                   ) / len(labels.items)

    def _redeliver(self, locale: str, note: str) -> bool:
        """Re-emit an already delivered locale file so it matches the job."""
        if not self.store.exists(7, "manifest"):
            return False
        intake = self._intake()
        manifest = self.store.read(7, "manifest", DeliverablesManifest)
        out = self.store.stage_dir(7) / f"translated.{locale}.jsonl"
        emit_translations(self._run_db(locale), out,
                          source_lang=intake.source_lang, locale=locale)
        files = dict(manifest.files)
        files[f"translated.{locale}"] = str(out)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.store.write(7, "manifest", manifest.model_copy(update={
            "files": files,
            "glossary_asset_version": self._glossary_version(),
            "changelog": [*manifest.changelog, f"{stamp} {note}"]}),
            produced_by="code:deliverables@1")
        return True

    def _record_write_back(self, kind: str, locale: str, session_id: str,
                           by: str, result: dict) -> None:
        import json
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        folder = self.store.job_dir / "post-edits"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{stamp}-{kind}-{locale}-{session_id[:8]}.json").write_text(
            json.dumps({"at": stamp, "by": by, "kind": kind, "locale": locale,
                        "session_id": session_id, **result},
                       ensure_ascii=False, indent=2), encoding="utf-8")

    def apply_glossary_edits(self, locale: str, edits: List[dict], *,
                             by: str, session_id: str) -> dict:
        """Write an APPROVED post-editing glossary session back (D12).

        `edits`: term, status (confirmed | rejected | removed), target,
        resolution, added, note, type, context, snapshot.

        - confirmed → the term's translation, locked (a human approved it);
          `not_a_term` → dropped; `same_term` / `separate_term` → kept (a
          separate term arrives as its own added segment).
        - removed → dropped.  rejected → unchanged.
        - a term whose translation changed after the snapshot is skipped, and
          so is a term added here that another session added first with a
          different translation.

        Before G1 the staged glossary is updated and the health check
        re-runs (its blockers keep G1 shut). After G1 a NEW frozen version
        v<N+1> is written beside the old one, with who approved it and why;
        nothing is written when nothing changed. Returns the changed terms
        so the caller can review the sentences that use them.
        """
        import json

        from .glossary_versions import frozen_path, load_latest
        if locale not in self._intake().target_locales:
            raise ValueError(f"{locale!r} is not a target locale of this job")
        s3 = self.store.stage_dir(3)
        frozen = self.approved("G1")
        if frozen:
            version, terms = load_latest(s3, locale)
            # Everything but the terms (forbidden renderings, #143) carries
            # into the next version unchanged.
            base_payload = json.loads(frozen_path(s3, locale, version)
                                      .read_text(encoding="utf-8")
                                      ).get("payload", {}) if version else {}
        else:
            staged_path = s3 / f"t1.{locale}.staged.json"
            if not staged_path.exists():
                raise ValueError("the glossary is not ready yet")
            version = 0
            base_payload = json.loads(staged_path.read_text(encoding="utf-8"))
            terms = base_payload.get("terms", {})
        by_key = {name.lower(): name for name in terms}
        result = {"added": 0, "changed": 0, "removed": 0, "unchanged": 0,
                  "rejected": 0, "skipped": [], "changed_terms": []}
        for edit in edits:
            term, status = edit["term"], edit["status"]
            name = by_key.get(term.lower())
            old = terms.get(name) if name else None
            if status == "rejected":
                result["rejected"] += 1
                continue
            drop = status == "removed" or (
                status == "confirmed" and edit.get("resolution") == "not_a_term")
            if old is not None and not edit.get("added") and \
                    (old.get("translation") or "") not in (
                        edit.get("snapshot") or "", edit.get("target") or ""):
                result["skipped"].append({
                    "term": term, "reason": "changed in the glossary after "
                    "the session started"})
                continue
            if old is not None and edit.get("added") and \
                    (old.get("translation") or "") != (edit.get("target") or ""):
                # Added here, but another session (sessions may run side by
                # side) put it in the glossary first, translated otherwise.
                result["skipped"].append({
                    "term": term, "reason": "added to the glossary by another "
                    "session with a different translation"})
                continue
            if drop:
                if old is not None:
                    del terms[name]
                    result["removed"] += 1
                    result["changed_terms"].append(name)
                else:
                    result["unchanged"] += 1
                continue
            if status != "confirmed":
                continue
            entry = dict(old or {})
            entry["translation"] = edit["target"]
            entry["locked"] = True
            if edit.get("type") and (old is None or edit.get("added")):
                entry["type"] = edit["type"]
            entry.setdefault("type", "other")
            if edit.get("context") and not entry.get("context_sample"):
                entry["context_sample"] = edit["context"]
            if edit.get("note"):
                entry["notes"] = edit["note"]
            key = name or term
            if old is None:
                result["added"] += 1
                result["changed_terms"].append(key)
            elif entry != old:
                result["changed"] += 1
                if (old.get("translation") or "") != edit["target"]:
                    result["changed_terms"].append(key)
            else:
                result["unchanged"] += 1
            terms[key] = entry

        touched = result["added"] + result["changed"] + result["removed"]
        result["where"], result["version"] = (
            ("frozen", version) if frozen else ("staged", None))
        if touched and frozen:
            new_version = version + 1
            frozen_path(s3, locale, new_version).write_text(json.dumps(
                {"schema": "GlossaryT1", "asset_version": new_version,
                 "frozen_at_gate": "post-edit",
                 "based_on": version, "approved_by": by,
                 "session_id": session_id,
                 "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 "changes": {k: result[k] for k in
                             ("added", "changed", "removed", "changed_terms")},
                 "payload": {**base_payload, "terms": terms}},
                ensure_ascii=False, indent=2), encoding="utf-8")
            result["version"] = new_version
            glossary_memory.remember(self, locale,
                                     {**base_payload, "terms": terms},
                                     new_version)
            from . import glossary_log
            glossary_log.append(
                self, "version_written", by=by, locale=locale,
                version=f"v{new_version}", based_on=f"v{version}",
                session_id=session_id,
                **{k: result[k] for k in ("added", "changed", "removed",
                                          "changed_terms")})
        elif touched:
            from . import glossary_log
            glossary_log.append(
                self, "staged_edited", by=by, locale=locale,
                session_id=session_id,
                **{k: result[k] for k in ("added", "changed", "removed",
                                          "changed_terms")})
            (s3 / f"t1.{locale}.staged.json").write_text(json.dumps(
                {**base_payload, "terms": terms}, ensure_ascii=False,
                indent=2), encoding="utf-8")
            report = health_check(terms, locale,
                                  [u.text for u in self._uniques()])
            self.store.write(3, f"health.{locale}", report,
                             produced_by="code:health-check@1")
            result["blockers"] = [b.message for b in report.blockers]
        if touched:
            self._write_glossary_tables()
        self._record_write_back("glossary", locale, session_id, by, result)
        return result

    def _do_testing(self, stage: Stage, provider: Provider,
                    dry_run: bool) -> None:
        intake = self._intake()
        locale = stage.target
        from . import drop_apply
        plan, fingerprint = run_testing_stage(
            provider, game=intake.game, locale=locale,
            run_db=self._run_db(locale),
            tester_hours=self.control["tester_hours"],
            style_brief=self._style(), dry_run=dry_run,
            uids=drop_apply.work_uids(self))
        self.store.write(6, f"test_plan.{locale}", plan,
                         produced_by="agent:test-case-generator@1",
                         model_fingerprint=fingerprint)

    def _do_release(self, stage: Stage, provider: Provider,
                    dry_run: bool) -> None:
        intake = self._intake()
        if stage.target:
            market = self.store.read(0, "market_report", MarketReport)
            kit, fingerprint = run_marketing(
                provider, intake=intake, locale=stage.target,
                run_db=self._run_db(stage.target),
                style_brief=self._style(), market_summary=market.summary,
                dry_run=dry_run)
            self.store.write(7, f"marketing_kit.{stage.target}", kit,
                             produced_by="agent:marketing-writer@1",
                             model_fingerprint=fingerprint)
            return
        files: Dict[str, str] = {}
        for locale in intake.target_locales:
            out = self.store.stage_dir(7) / f"translated.{locale}.jsonl"
            emit_translations(self._run_db(locale), out,
                              source_lang=intake.source_lang, locale=locale)
            files[f"translated.{locale}"] = str(out)
        today = datetime.now(timezone.utc).date()
        rnd = self._round()
        if rnd:
            from . import drops
            counts = (drops.applied(self, rnd["n"]) or {}).get("counts", {})
            changelog = [
                f"source version {rnd['n']} delivered {today}: "
                f"{counts.get('added', 0)} added, "
                f"{counts.get('changed', 0)} changed, "
                f"{counts.get('returned', 0)} returned, "
                f"{counts.get('removed', 0)} removed (not delivered); the "
                f"files hold every current string"]
        else:
            changelog = [f"initial delivery {today}"]
        manifest = build_manifest(
            self.job_id, intake.target_locales, files,
            glossary_asset_version=self._glossary_version(),
            changelog=changelog)
        self.store.write(7, "manifest", manifest,
                         produced_by="code:deliverables@1")
