"""Chat orchestrator — the natural-language interface layer OVER the
deterministic Job Controller.

Two-layer contract (design §1/§7 preserved exactly):

- The orchestrator LLM interprets the operator's text and decides WHICH
  controller tools to call. It cannot skip a stage, write an artifact, or
  clear a gate on its own initiative, because those capabilities simply do
  not exist in its tool set — a missing tool is a guarantee, a prompt rule
  is only a suggestion. `approve` exists but records the OPERATOR (the
  human named at chat start) and the controller still validates gate order.
- Execution stays deterministic: every tool is a thin wrapper over the
  same `Job` API the CLI uses.

The loop is provider-agnostic (works on any `Provider.complete`): each
step the model returns ONE JSON `ToolCall`; observations are appended to
the transcript; `respond` ends the turn. Hard cap on steps per turn.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from pydantic import Field

from . import prompts
from .reply_language import rule as reply_rule
from . import outputs as outputs_mod
from .controller import GATE_NAMES, Job
from .llm import Provider, complete_json
from .context import (Block, ContextAssembler, REQUEST_LABEL, TIER_EPISODIC,
                      TIER_EVIDENCE, TIER_PLAYBOOK, TIER_SYSTEM, TIER_TASK,
                      estimate_tokens, history_blocks)
from .episodic import EpisodicMemory
from .memory import RunDB
from .schemas import IntakeBrief, Strict
from .skill_docs import SkillLibrary
from .safe_names import sanitize_tool_args
from .tenancy import TenantError, resolve_read, resolve_write

# Tool calls one turn may make. 20 covers a legitimate multi-file session
# — list a drop, inspect five spreadsheets, standardize four locales,
# verify each — with headroom. Deliberately not much higher: both loops
# seen in practice made ZERO progress, so a bigger budget would have
# bought more wasted calls and a longer wait, not a better answer. The
# repeat-call breaker below is what actually stops those.
MAX_STEPS_PER_TURN = 20

# How many times one tool may return an IDENTICAL result (same tool, same
# args, same output) before the turn stops.
#
# Two was too tight for SUCCESS: re-reading a directory listing before
# acting on it is ordinary planning, and cutting the turn there stopped
# real work. Three is the point where it is a loop rather than a
# re-read. Failures keep the tighter bound — an identical error cannot
# become a different one, so a second attempt is already pointless.
REPEAT_FAILURE_LIMIT = 2
REPEAT_SUCCESS_LIMIT = 3

# The context budget. Owned in ONE place (context.ContextAssembler) rather
# than emerging from constants that never knew about each other: before
# this, SYSTEM (~2.7k) + OBSERVATION_LIMIT × MAX_STEPS_PER_TURN could reach
# ~50k tokens with history on top, and nothing in the code could say so.
#
# 100k is a deliberately CONSERVATIVE flat value: every current model
# serves at least this, so the budget can never promise room the API
# refuses. It is not this pipeline's default model's actual window — that
# number is not recorded anywhere in the codebase, and guessing it here
# would put a second unmeasured constant into a system whose whole
# complaint is unmeasured constants. Raise it per-model (or make it
# provider-derived) once the real window is known; `over_budget` on the
# assembled result is the signal if it is ever set too high.
CONTEXT_BUDGET_TOKENS = 100_000
REPLY_RESERVE_TOKENS = 2_000      # headroom for the model's own answer


def max_steps_per_turn() -> int:
    """Step cap, overridable via ``$ORBIT8_MAX_STEPS``.

    Tunable per box for the same reason as the context budget: what counts
    as "a long turn" depends on how many locales and files a project has,
    and that should not require editing source.
    """
    import os
    raw = os.environ.get("ORBIT8_MAX_STEPS")
    if not raw:
        return MAX_STEPS_PER_TURN
    try:
        value = int(raw)
    except ValueError:
        return MAX_STEPS_PER_TURN
    return value if value > 0 else MAX_STEPS_PER_TURN


def context_budget() -> int:
    """The token budget, overridable via ``$ORBIT8_CONTEXT_BUDGET``.

    An env override exists because this number is provisional: it should
    track the model's real window, and changing that must not require
    editing source. An unparseable or non-positive value falls back to the
    conservative default rather than raising — a bad env var should not
    make the chat interface unusable.
    """
    import os
    raw = os.environ.get("ORBIT8_CONTEXT_BUDGET")
    if not raw:
        return CONTEXT_BUDGET_TOKENS
    try:
        value = int(raw)
    except ValueError:
        return CONTEXT_BUDGET_TOKENS
    return value if value > 0 else CONTEXT_BUDGET_TOKENS

OBSERVATION_LIMIT = 12000         # chars of tool output fed back to the model
# inspect_file's window must stay UNDER OBSERVATION_LIMIT: the outer cap
# applies to the whole JSON envelope (filename, counts, offsets), so a
# window sized at the cap would have its tail clipped again a layer later
# and the paging offsets would lie.
INSPECT_TEXT_LIMIT = 8000         # default inspect_file text window
INSPECT_TEXT_MAX = 10000          # ceiling a caller may request


#: job_files (#17): the groups, in the order a person looks for them.
JOB_FILE_GROUPS = (
    ("delivery", "Delivered files"),
    ("translation", "Translations"),
    ("lqa_report", "LQA reports"),
    ("glossary", "Glossary files"),
    ("export", "Other exports"),
    ("source", "Uploaded source files"),
    ("stage", "Working files of each step"),
)
JOB_FILES_PER_GROUP = 25


class ToolCall(Strict):
    tool: str
    args: Dict[str, object] = Field(default_factory=dict)
    message: Optional[str] = None      # required when tool == "respond"


#: The step protocol: structure, not wording. One JSON `ToolCall` a step.
PROTOCOL = (
    'Respond with ONE JSON object per step, no prose, no fences: '
    '{"tool": "<tool name>", "args": {...}}. End the turn with '
    '{"tool": "respond", "args": {}, "message": "<your answer>"}.')

# The system prompt and the tool guide (what each tool is for and when to
# use it) are prompt-pack text: see prompts.py and docs/PROMPTS.md.
SYSTEM = prompts.text("chat.system") + "\n\n" + PROTOCOL

# #94: job actions come from the registry the web's buttons also use, so
# the chat can do whatever the page can; plus the words operators use for
# them, and the rule for proposing one. `{action_words}` in the pack text
# is filled from the registry's synonyms.
VOCABULARY = prompts.text("chat.vocabulary", action_words="{action_words}")


def _action_words() -> str:
    """One line per job action, from the registry's synonyms (#94): the
    words live in one place, the action that runs them."""
    from .actions import ACTIONS
    return "\n".join(f"- {', '.join(repr(w) for w in a.synonyms)} → "
                     f"`{a.name}`" for a in ACTIONS.values())


def action_words() -> dict:
    """Action -> synonyms, for selecting operation skills by request."""
    from .actions import ACTIONS
    return {a.name: a.synonyms for a in ACTIONS.values()}


def _full_system() -> str:
    from .actions import system_section
    vocabulary = VOCABULARY.replace("{action_words}", _action_words())
    return f"{SYSTEM}\n\n{system_section()}\n\n{vocabulary}"


SYSTEM = _full_system()


class ChatOrchestrator:
    def __init__(self, job: Job, provider: Provider, *, operator: str,
                 provider_factory=None, dry_run: bool = False,
                 on_action: Optional[Callable[[str, str], None]] = None,
                 on_start: Optional[Callable[[str, dict], None]] = None,
                 trace_path: Optional[Path] = None,
                 skills: Optional["SkillLibrary"] = None,
                 assembler: Optional[ContextAssembler] = None,
                 episodic: Optional[EpisodicMemory] = None):
        self.job = job
        self.provider = provider
        self.operator = operator
        # PLAN §8: stage playbooks, selected by what the Controller derives
        # rather than by the operator's phrasing. Optional — a session with
        # no library behaves exactly as before.
        self.skills = skills
        self.provider_factory = provider_factory
        self.dry_run = dry_run
        self.on_action = on_action or (lambda tool, result: None)
        # fired BEFORE a tool runs, so a long call is visibly running
        # rather than indistinguishable from a hang
        self.on_start = on_start or (lambda tool, args: None)
        #: Polled between steps; True ends the turn (the console's Stop).
        self.stop_requested: Callable[[], bool] = lambda: False
        #: The language the operator chose for replies (reply_language);
        #: None answers in the operator's own language.
        self.reply_language: Optional[str] = None
        self.history: List[tuple] = []      # (role, text)
        # The Context Manager: ONE owner for what the model sees, replacing
        # three constants that each capped a different thing and none of
        # which knew the others existed. The system prompt is charged
        # against the budget here because the provider sends it separately.
        self.assembler = assembler or ContextAssembler(
            budget_tokens=context_budget(),
            reserve_tokens=REPLY_RESERVE_TOKENS + estimate_tokens(SYSTEM))
        self.episodic = episodic
        # How job actions run (#94): the web sets this to its runner-backed
        # context (background tasks with progress); None runs them here.
        self.action_context = None
        # debugging surface: full tool args + untruncated results, in
        # memory for /debug and on disk for post-mortem (JSONL).
        self.trace: List[dict] = []
        self.trace_path = Path(trace_path) if trace_path else None
        self.turn_no = 0

    def _locale_provider(self, args: dict):
        """The provider a per-locale tool should run on.

        Chat sessions are started with `--provider`, and a tool that
        constructs its own client silently ignores it: `--provider gemini`
        would still bill DeepSeek. The session's provider is the answer,
        with the factory preferred when there is one so a per-locale
        provider choice still reaches these tools.
        """
        if self.dry_run:
            return None
        if self.provider_factory:
            return self.provider_factory(str(args.get("locale", "en")))
        return self.provider

    # ------------------------------------------------------------- tools

    def _t_status(self, args: dict) -> str:
        control = self.job.control
        stage = self.job.derive()
        intake = self.job.store.read(0, "intake", IntakeBrief)
        counts = {}
        for locale in intake.target_locales:
            path = self.job.store.run_db_path(locale)
            if path.exists():
                counts[locale] = RunDB(path).counts()
        return json.dumps({
            "phase": stage.phase, "action": stage.action,
            "pending_gate": stage.gate,
            "gate_name": GATE_NAMES.get(stage.gate) if stage.gate else None,
            "target": stage.target,
            "approvals": control["approvals"], "counts": counts},
            ensure_ascii=False, default=str)

    def _t_next_step(self, args: dict) -> str:
        stage = self.job.next_step(self.provider_factory,
                                   dry_run=self.dry_run)
        after = self.job.derive()
        return json.dumps({
            "ran": None if stage.gate else
                   {"phase": stage.phase, "action": stage.action,
                    "target": stage.target},
            "now": {"phase": after.phase, "action": after.action,
                    "pending_gate": after.gate}}, ensure_ascii=False)

    def _t_approve(self, args: dict) -> str:
        gate = str(args.get("gate", ""))
        self.job.approve(gate, by=self.operator,
                         note="approved via orbit8 chat")
        return f"{gate} approved by {self.operator}"

    def _t_read_artifact(self, args: dict) -> str:
        stage = int(args.get("stage", -1))
        name = str(args.get("name", ""))
        path = self.job.store.stage_dir(stage) / f"{name}.json"
        if not path.exists():
            return f"error: no artifact {name!r} in stage {stage}"
        return path.read_text(encoding="utf-8")

    def _t_list_artifacts(self, args: dict) -> str:
        stage = int(args.get("stage", -1))
        directory = self.job.store.stage_dir(stage)
        if not directory.exists():
            return "[]"
        return json.dumps(sorted(p.name for p in directory.iterdir()))

    def _t_job_files(self, args: dict) -> str:
        """Every file of the job, grouped the way a person asks about
        them (#17): one call answers "what files has it produced?",
        where the model used to walk folders with list_files and lose
        track. "produced" counts the files a person would open or send."""
        files = outputs_mod.list_job_files(self.job.store.job_dir,
                                           self.project_root)
        groups = []
        for kind, label in JOB_FILE_GROUPS:
            mine = sorted((f for f in files if f["kind"] == kind),
                          key=lambda f: (f["stage"] if f["stage"] is not None
                                         else -1, f["path"]))
            if not mine:
                continue
            group = {"kind": kind, "label": label, "count": len(mine),
                     "files": [{k: f[k] for k in
                                ("filename", "path", "locale", "stage",
                                 "size") if f.get(k) is not None}
                               for f in mine[:JOB_FILES_PER_GROUP]]}
            if len(mine) > JOB_FILES_PER_GROUP:
                group["more"] = len(mine) - JOB_FILES_PER_GROUP
            if kind == "stage":
                by_step: Dict[str, int] = {}
                for f in mine:
                    step = f"step {f['stage']}" if f["stage"] is not None \
                        else "other"
                    by_step[step] = by_step.get(step, 0) + 1
                group["by_step"] = by_step
            groups.append(group)
        # What a person means by "produced": files to open or send, not
        # the pipeline's own working files or their upload.
        produced = sum(g["count"] for g in groups
                       if g["kind"] not in ("source", "stage"))
        result: Dict[str, object] = {"produced": produced, "groups": groups}
        if not produced:
            working = sum(g["count"] for g in groups if g["kind"] == "stage")
            result["note"] = (
                "Nothing to open or send yet: no deliveries, translations, "
                "reports, glossaries or exports. Say so plainly"
                + (f"; the steps so far have written {working} working "
                   "file(s), listed under 'Working files of each step'."
                   if working else "."))
        return json.dumps(result, ensure_ascii=False)

    def _t_flagged(self, args: dict) -> str:
        locale = str(args.get("locale", ""))
        limit = int(args.get("limit", 10))
        path = self.job.store.run_db_path(locale)
        if not path.exists():
            return f"error: no run DB for locale {locale!r}"
        rows = RunDB(path).by_status("flagged", "mtpe")[:limit]
        return json.dumps([{
            "uid": r["uid"], "source": r["text"], "target": r["target"],
            "domain": r["domain"], "reason": r["resolution"],
            "findings": [f.message for f in r["findings"]]}
            for r in rows], ensure_ascii=False)

    # ------------------------------------------------------- file tools

    @property
    def project_root(self) -> Path:
        """The folder holding this job's jobs root."""
        return self.job.store.root.resolve().parent

    @property
    def tenant_id(self) -> str:
        """The organization this job belongs to — the confidentiality
        boundary for file access (see tenancy.py)."""
        try:
            return self.job.control.get("tenant_id") or "default"
        except Exception:                      # pragma: no cover - guard
            return "default"

    def _confine(self, raw: str) -> Path:
        """Resolve a path for WRITING (and for reads that should not
        cross a project boundary).

        Stays inside this job's project folder, always. Cross-project
        reads are a deliberate feature (`_confine_read`); cross-project
        WRITES are not — even within one organization, a job writing into
        another project's tree modifies assets nobody asked it to touch,
        and 30-deliverables/ is meant to be immutable.
        """
        return resolve_write(raw, project_root=self.project_root,
                             tenant_id=self.tenant_id)

    def _record_outputs(self, tool: str, args: dict, observation: str,
                        since: float) -> None:
        """Add the files this call wrote to the job's output manifest, so
        the web UI can list deliverables written outside the job folder
        (30-deliverables/, 40-reference/, a custom out_dir). Best effort:
        a failure here must never turn a successful tool call into an
        error."""
        try:
            files = outputs_mod.written_files(
                args, observation, since=since, resolve=self._confine)
            locale = args.get("locale") or args.get("target_lang")
            outputs_mod.record_outputs(
                self.job.store.job_dir, files, tool=tool,
                locale=str(locale) if locale else None)
        except Exception as err:               # pragma: no cover - guard
            self._trace("outputs_error", tool=tool, error=str(err))

    def _confine_read(self, raw: str) -> Path:
        """Resolve a path for READING, allowing same-organization
        siblings.

        An agent that cannot see the org's other projects cannot learn
        from their glossaries, style guides or prior decisions — every
        project starts from nothing. But the boundary is the ORGANIZATION
        (`tenant_id`), not the folder: a sibling belonging to another
        client is refused, and so is one whose owner cannot be confirmed.
        Unmarked is treated as foreign, never as public.
        """
        return resolve_read(raw, project_root=self.project_root,
                            tenant_id=self.tenant_id)

    def _t_list_files(self, args: dict) -> str:
        raw = str(args.get("dir", ""))
        directory = self._confine_read(raw)
        if not directory.is_dir():
            return f"error: not a directory: {directory}"
        children = [p for p in sorted(directory.iterdir())
                    if p.name != ".DS_Store"]
        entries = [(p.name + "/" if p.is_dir() else
                    f"{p.name} ({p.stat().st_size}B)") for p in children]
        # A bare name list left the model unable to say what to pass next,
        # so it re-listed the same directory five times. Returning the
        # DIRECTORY and ready-to-use child paths makes the next call
        # obvious instead of a guess.
        subdirs = [f"{raw.rstrip('/')}/{p.name}" if raw else p.name
                   for p in children if p.is_dir()]
        result = {"dir": str(directory), "entries": entries[:60]}
        if subdirs:
            result["subdirectories"] = subdirs[:20]
            result["note"] = ("To look inside one, call list_files again "
                              "with a path from 'subdirectories' — not "
                              "the same 'dir' as this call.")
        if len(entries) > 60:
            result["truncated"] = f"{len(entries) - 60} more not shown"
        return json.dumps(result, ensure_ascii=False)

    @staticmethod
    def _tabular_preview(path: Path, suffix: str) -> Dict[str, object]:
        """Sheets, headers and a few rows — what a spreadsheet actually is.

        The question an operator asks of a localization spreadsheet is
        always "which column is the source and which is the target", so
        that is what this answers. Column letters are included because the
        adapter-writer prompt refers to them.
        """
        preview: Dict[str, object] = {"format": suffix.lstrip(".")}
        try:
            if suffix in (".csv", ".tsv"):
                import csv as _csv
                delimiter = "\t" if suffix == ".tsv" else ","
                with path.open("r", encoding="utf-8-sig",
                               errors="replace", newline="") as handle:
                    rows = []
                    for index, row in enumerate(_csv.reader(
                            handle, delimiter=delimiter)):
                        if index > 5:
                            break
                        rows.append([cell[:60] for cell in row])
                preview.update(header=rows[0] if rows else [],
                               sample_rows=rows[1:])
                return preview

            from openpyxl import load_workbook
            # read_only + values_only: a localization export can be tens of
            # MB, and nothing here needs formatting or formulas.
            book = load_workbook(path, read_only=True, data_only=True)
            preview["sheets"] = book.sheetnames
            sheets = []
            for name in book.sheetnames[:3]:
                sheet = book[name]
                rows = []
                for index, row in enumerate(
                        sheet.iter_rows(max_row=6, values_only=True)):
                    rows.append(["" if cell is None else str(cell)[:60]
                                 for cell in row])
                    if index >= 5:
                        break
                sheets.append({
                    "sheet": name,
                    "rows_total": sheet.max_row,
                    "columns": [chr(65 + n) if n < 26 else f"col{n}"
                                for n in range(len(rows[0]))] if rows else [],
                    "header": rows[0] if rows else [],
                    "sample_rows": rows[1:],
                })
            book.close()
            preview["sheet_preview"] = sheets
        except Exception as err:
            # Report the failure rather than falling back to a byte peek:
            # binary noise is what caused the loop this method exists to
            # prevent.
            preview["error"] = f"could not read as a spreadsheet: {err}"
        return preview

    def _t_inspect_file(self, args: dict) -> str:
        path = self._confine_read(str(args.get("path", "")))
        raw = path.read_bytes()
        info: Dict[str, object] = {"file": path.name, "bytes": len(raw)}
        suffix = path.suffix.lower()
        if suffix == ".po":
            from .exports import read_po_entries
            entries = read_po_entries(path)
            filled = sum(1 for _, _, t, _ in entries if t.strip())
            info.update(entries=len(entries), msgstr_filled=filled,
                        sample=[{"key": k[:16], "msgid": s[:60],
                                 "msgstr": t[:60]}
                                for k, s, t, _ in entries[:3]])
        elif suffix in (".xlsx", ".xlsm", ".csv", ".tsv"):
            # A spreadsheet is not text. Falling through to the byte peek
            # handed the model `PK\x03\x04…` (an xlsx is a zip), which
            # answers nothing about the columns — so it called inspect
            # again, and again, and burned the whole step budget on a tool
            # that "succeeded" every time.
            info.update(self._tabular_preview(path, suffix))
        else:
            # Text peek. The old flat 800-byte cap silently hid the tail of
            # every generated report (a compare .md is ~5KB, its .json
            # ~30KB), so a model asked "which entry?" saw only the summary
            # header and had to guess. ``offset``/``limit`` let it page to
            # the answer instead, and ``truncated`` says so out loud —
            # unreported truncation is what turns a partial read into a
            # confident wrong claim.
            text = raw.decode("utf-8-sig", "replace")
            offset = max(0, int(args.get("offset") or 0))
            limit = int(args.get("limit") or INSPECT_TEXT_LIMIT)
            limit = max(1, min(limit, INSPECT_TEXT_MAX))
            chunk = text[offset:offset + limit]
            info.update(chars=len(text), offset=offset, head=chunk)
            end = offset + len(chunk)
            if end < len(text):
                info["truncated"] = True
                info["next_offset"] = end
                info["remaining_chars"] = len(text) - end
        return json.dumps(info, ensure_ascii=False)

    @staticmethod
    def _read_table(path: Path):
        """(header, rows) from a spreadsheet, or None if not one.

        Deterministic, no model call. A term sheet is a plain table with
        named columns — using a generated adapter for it would key the
        cache by file suffix while the script hardcodes one language's
        column, so the ja adapter would be reused for ko and quietly emit
        Japanese.
        """
        suffix = path.suffix.lower()
        try:
            if suffix in (".csv", ".tsv"):
                import csv as _csv
                with path.open("r", encoding="utf-8-sig", errors="replace",
                               newline="") as handle:
                    rows = list(_csv.reader(
                        handle, delimiter="\t" if suffix == ".tsv" else ","))
                return (rows[0], rows[1:]) if rows else None
            if suffix in (".xlsx", ".xlsm"):
                from openpyxl import load_workbook
                book = load_workbook(path, read_only=True, data_only=True)
                sheet = book[book.sheetnames[0]]
                rows = [["" if cell is None else str(cell) for cell in row]
                        for row in sheet.iter_rows(values_only=True)]
                book.close()
                return (rows[0], rows[1:]) if rows else None
        except Exception:
            return None
        return None

    def _standardize_all_locales(self, files, intake, out_dir: Path,
                                 source_column: str, column_map: dict,
                                 stem: str) -> str:
        """Every locale from one multi-language sheet, in one call.

        Output stays one file per locale because that is what the LQA
        cascade consumes: T1 checks placeholders and width against ONE
        target, T2 checks consistency within ONE locale, T3 reviews ONE
        language pair. A merged file could not say which locale a finding
        belongs to.

        What this removes is the WASTE, not the format: reading the same
        sheet four times, and re-deriving how to read it four times.

        Failures are per-locale — one bad column must not cost the others,
        and the operator needs to know exactly which one to fix.
        """
        from .exports import emit_bilingual_jsonl

        # Read the sheet ONCE with the deterministic reader. A term sheet
        # is a plain table with named columns, so there is nothing here
        # that needs a generated adapter — and using one would key the
        # cache by suffix while the script itself hardcodes a column,
        # which is how the wrong language ends up in a reused adapter.
        table = self._read_table(files[0]) if len(files) == 1 else None

        results, failures = [], []
        if table is not None:
            header, rows = table
            if source_column not in header:
                return json.dumps({
                    "status": "failed", "written": [],
                    "failed": [f"source column {source_column!r} not found; "
                               f"headers are {header}"]}, ensure_ascii=False)
            source_index = header.index(source_column)
            for locale, column in column_map.items():
                if locale not in intake.target_locales:
                    failures.append(
                        f"{locale}: not a target locale of this job "
                        f"({', '.join(intake.target_locales)})")
                    continue
                if str(column) not in header:
                    failures.append(
                        f"{locale}: column {column!r} not found; headers "
                        f"are {header}")
                    continue
                target_index = header.index(str(column))
                pairs = [(row[source_index], row[source_index],
                          row[target_index], str(files[0]))
                         for row in rows
                         if len(row) > max(source_index, target_index)
                         and str(row[source_index]).strip()]
                out = out_dir / f"{stem}_{intake.source_lang}-{locale}.jsonl"
                try:
                    from .exports import _write_pairs
                    empty = sum(1 for _k, _s, t, _l in pairs
                                if not str(t).strip())
                    written, _ = _write_pairs(
                        pairs, out, source_lang=intake.source_lang,
                        target_lang=locale, empty=empty, identical=0)
                except Exception as err:
                    failures.append(f"{locale} (column {column!r}): {err}")
                    continue
                results.append({"locale": locale, "column": column,
                                "written": written,
                                "empty_targets_included": empty,
                                "path": str(out)})
            return json.dumps({
                "status": "complete" if results and not failures
                          else ("partial" if results else "failed"),
                "written": results, "failed": failures,
                "next": ("Each locale has its own file — the LQA cascade "
                         "audits ONE language pair at a time. Do not "
                         "re-run these; report the paths and counts."
                         if results else
                         "Nothing was written; fix the errors above.")},
                ensure_ascii=False)
        for locale, column in column_map.items():
            if locale not in intake.target_locales:
                failures.append(
                    f"{locale}: not a target locale of this job "
                    f"({', '.join(intake.target_locales)})")
                continue
            out = out_dir / f"{stem}_{intake.source_lang}-{locale}.jsonl"
            try:
                written, empty = emit_bilingual_jsonl(
                    files, out, source_lang=intake.source_lang,
                    target_lang=locale,
                    columns=[source_column, str(column)],
                    fallback=self.job._bilingual_fallback(self.provider,
                                                          self.dry_run))
            except Exception as err:
                failures.append(f"{locale} (column {column!r}): {err}")
                continue
            results.append({"locale": locale, "column": column,
                            "written": written,
                            "empty_targets_included": empty,
                            "path": str(out)})
        return json.dumps({
            "status": "complete" if results and not failures
                      else ("partial" if results else "failed"),
            "written": results, "failed": failures,
            "next": ("Each locale has its own file — the LQA cascade "
                     "audits ONE language pair at a time. Do not re-run "
                     "these; report the paths and counts."
                     if results else
                     "Nothing was written; fix the errors above.")},
            ensure_ascii=False)

    def _t_standardize(self, args: dict) -> str:
        from .exports import emit_bilingual_jsonl, emit_flat_json
        from .ingest import ingest_any
        from .schemas import IntakeBrief
        files = [self._confine(str(f)) for f in args.get("files", [])]
        output = str(args.get("output", ""))
        if not files:
            return "error: no files given"
        intake = self.job.store.read(0, "intake", IntakeBrief)
        # Where the output lands is a real decision, not a constant. A
        # glossary belongs in the PROJECT's 40-reference/glossary/, where
        # every later stage resolves it (project_paths.py); a job's
        # exports/ is the right home only for job-scoped conversions.
        # Hardcoding it forced the agent to say "the tool will not let me
        # put this where you asked" — accurate, and a missing capability.
        # `_confine` (write path) keeps it inside this project.
        if args.get("out_dir"):
            out_dir = self._confine(str(args["out_dir"]))
        else:
            out_dir = self.job.store.job_dir / "exports"
        if output == "source_json":
            name = str(args.get("out_name") or "strings")
            if not name.endswith(".json"):
                name += ".json"
            out = out_dir / name
            fallback = self.job._adapter_fallback(self.provider,
                                                  self.dry_run)
            records = []
            for file in files:
                records.extend(ingest_any(file, fallback=fallback))
            count = emit_flat_json(records, out)
            return json.dumps({
                "status": "complete", "written": count, "path": str(out),
                "next": ("This file is DONE — do not call standardize for "
                         "it again. Report the path and count to the "
                         "operator.")})
        if output == "bilingual_jsonl":
            # `column_map` supplies the locales itself (one per column), so
            # it is handled BEFORE the single-locale rules below — asking
            # it for one `target_lang` would be asking the wrong question.
            column_map = args.get("column_map")
            if column_map:
                if not isinstance(column_map, dict):
                    return ('error: "column_map" maps locale → column '
                            'name, e.g. {"ja": "日本語", "ko": "한국어"}')
                source_column = str(args.get("source_column") or "")
                if not source_column:
                    return ('error: "column_map" needs "source_column" too '
                            '— which column holds the source language')
                return self._standardize_all_locales(
                    files, intake, out_dir, source_column, column_map,
                    str(args.get("out_name") or "glossary"))

            # Never guess the locale when several are configured. Falling
            # back to target_locales[0] labelled a Japanese file "zh-CN"
            # and wrote 400 rows nobody could use — a mislabelled export
            # is worse than a refusal, because it looks fine.
            locale = str(args.get("target_lang") or "")
            if not locale:
                if len(intake.target_locales) != 1:
                    return (f"error: this job has "
                            f"{len(intake.target_locales)} target locales "
                            f"({', '.join(intake.target_locales)}); pass "
                            f'"target_lang" to say which one this file '
                            f"holds")
                locale = intake.target_locales[0]
            if locale not in intake.target_locales:
                return (f"error: {locale!r} is not a target locale of this "
                        f"job ({', '.join(intake.target_locales)})")
            name = str(args.get("out_name")
                       or f"pairs_{intake.source_lang}-{locale}")
            if not name.endswith(".jsonl"):
                name += ".jsonl"
            out = out_dir / name
            # Cheap structural check BEFORE any model call. A single
            # non-.po file cannot yield pairs unless it holds both
            # languages in columns — and when it does not, the adapter
            # writer spends three attempts discovering that a file cannot
            # be paired with itself (~190s observed). A .po is exempt: it
            # carries msgid AND msgstr, so one file is genuinely enough.
            # `columns` names which two columns to pair when one sheet
            # holds several languages — a term sheet
            # (English/简体中文/繁體中文/한국어/日本語) is one row per
            # concept with FOUR target columns, so "source + target file"
            # does not describe it and neither pipeline format fits. With
            # the columns named, one sheet yields one pair set per locale.
            columns = args.get("columns") or []
            single = [f for f in files if f.suffix.lower() != ".po"]

            # A multi-language sheet maps to SEVERAL locales at once.
            # The OUTPUT must stay one source+target per file — the LQA
            # cascade checks placeholders, consistency and semantics
            # against ONE target, and a merged report could not say which
            # locale a finding belongs to. But re-reading the same sheet
            # four times to say that is pure waste, so one call can emit
            # every locale.
            if columns and len(columns) != 2:
                return ('error: "columns" takes exactly two names — the '
                        'source column and the target column, e.g. '
                        '["English", "简体中文"]')
            if len(files) == 1 and single and not columns:
                preview = self._tabular_preview(files[0],
                                                files[0].suffix.lower())
                header = (preview.get("header")
                          or (preview.get("sheet_preview") or [{}])[0]
                          .get("header") or [])
                if len(header) < 3:
                    return (
                        f"error: {files[0].name!r} has {len(header)} "
                        f"column(s) — too few to hold both a source and a "
                        f"{locale} translation. If the source text is in a "
                        f"separate file, pass BOTH (source first, then the "
                        f"{locale} file) so they can be paired on key.")
            written, empty = emit_bilingual_jsonl(
                files, out, source_lang=intake.source_lang,
                target_lang=locale, columns=list(columns) or None,
                fallback=self.job._bilingual_fallback(self.provider,
                                                      self.dry_run))
            # `status: complete` and the explicit instruction are not
            # decoration: a bare {"written": 1395, "path": …} reads as
            # ambiguous, and the model re-issued the identical call three
            # times before the loop breaker stopped it — repeating work
            # that had already succeeded on the first try.
            return json.dumps({
                "status": "complete",
                "written": written,
                "empty_targets_included": empty,
                "path": str(out),
                "next": (f"This file is DONE — do not call standardize for "
                         f"{locale} again. Report the path and counts to "
                         f"the operator, or move on to another locale.")})
        return (f"error: unknown output {output!r}; use source_json or "
                f"bilingual_jsonl")

    def _t_update_glossary(self, args: dict) -> str:
        from .glossary_update import (TermDecision, load_decisions_xlsx,
                                      refresh_glossary,
                                      write_update_outputs)
        assets = self._confine(str(args.get("assets", "")))
        pe_po = self._confine(str(args.get("pe_po", "")))
        out_dir = self._confine(str(args.get("out_dir", "")))
        decisions = (load_decisions_xlsx(
            self._confine(str(args["decisions"])))
            if args.get("decisions") else [])
        for zh, en in dict(args.get("terms") or {}).items():
            decisions.append(TermDecision(zh=str(zh), en=str(en)))
        result = refresh_glossary(assets, pe_po, decisions)
        md = write_update_outputs(result, out_dir, assets)
        distilled = {}
        if args.get("distill"):
            from .glossary_update import (distill_term_glossary,
                                          write_term_glossary)
            zh_asset = json.loads(
                (Path(assets) / "zh_asset.json").read_text("utf-8"))
            glossary, ties = distill_term_glossary(
                zh_asset, result.updated_en, decisions)
            path = write_term_glossary(glossary, ties, out_dir)
            distilled = {"terms_xlsx": str(path),
                         "terms_total": len(glossary["terms"]),
                         "terms_locked":
                             glossary["metadata"]["locked_terms"],
                         "ties_excluded": len(ties)}
        return json.dumps(
            {"counts": result.counts(), "audit": str(md),
             **({"distilled": distilled} if distilled else {}),
             "review_xlsx": str(Path(str(out_dir))
                                / "glossary_review.xlsx"),
             "conflicts_open": result.conflicts_open[:8],
             "term_violations": result.term_violations[:8],
             "suggestions": result.suggestions[:8]}, ensure_ascii=False)

    def _t_translate_po(self, args: dict) -> str:
        from .po_translate import translate_untranslated
        provider = self._locale_provider(args)
        if provider is None:
            return json.dumps(
                {"error": "translate_po needs a real model; this session "
                          "is --dry-run"}, ensure_ascii=False)
        from .project_paths import resolve_glossary
        po_path = self._confine(str(args.get("po", "")))
        glossary, notes = resolve_glossary(
            hint=(self._confine(str(args["glossary"]))
                  if args.get("glossary") else None),
            start=po_path)
        if glossary is None:
            return json.dumps({"error": "no glossary resolved",
                               "notes": notes}, ensure_ascii=False)
        run = translate_untranslated(
            po_path, glossary,
            self._confine(str(args.get("out_dir", ""))),
            provider=provider, game=str(args.get("game", "")),
            locale=str(args.get("locale", "en")),
            batch_size=int(args.get("batch_size", 12)),
            reuse_from=(self._confine(str(args["reuse_from"]))
                        if args.get("reuse_from") else None))
        return json.dumps(
            {"glossary_used": str(glossary), "glossary_notes": notes,
             "entries_total": run.total, "untranslated": run.todo,
             "reused": len(run.reused),
             "prefilled": len(run.prefilled),
             "translated": len(run.translated),
             "repaired": run.repaired,
             "violations": run.violations[:10],
             "tokens_spent": run.tokens, "sanity_format": run.sanity,
             "mtpe_form": str(Path(str(args.get("out_dir", "")))
                              / "mtpe_form.xlsx")}, ensure_ascii=False)

    def _t_glossary_from_sheet(self, args: dict) -> str:
        """A client term sheet → the T1 termbase the deterministic gate reads.

        NOT a conversion of `bilingual_jsonl`. Those two artifacts carry
        different things: a JSONL row is a translation to be CHECKED, a
        termbase entry is a term that is LAW, with `locked`, `tier`,
        `forms` and provenance. Deriving a termbase from pairs would
        produce entries with none of that — a glossary where nothing is
        enforceable. The sheet still has the information; the JSONL has
        already discarded it, so this reads the sheet.
        """
        from datetime import date

        from .glossary_import import emit_rag_json

        sheet = self._confine_read(str(args.get("sheet", "")))
        if not sheet.exists():
            return f"error: no such file: {sheet}"
        table = self._read_table(sheet)
        if table is None:
            return (f"error: could not read {sheet.name} as a spreadsheet "
                    f"(need .xlsx/.xlsm/.csv/.tsv)")
        header, rows = table
        source_column = str(args.get("source_column", ""))
        target_column = str(args.get("target_column", ""))
        for column in (source_column, target_column):
            if column not in header:
                return (f"error: column {column!r} not found; headers are "
                        f"{header}")
        locale = str(args.get("locale", ""))
        intake = self.job.store.read(0, "intake", IntakeBrief)
        if locale not in intake.target_locales:
            return (f"error: {locale!r} is not a target locale of this job "
                    f"({', '.join(intake.target_locales)})")

        source_index = header.index(source_column)
        target_index = header.index(target_column)
        # Locked is OFF unless asked for: a client sheet is a proposal
        # until a human ratifies it, and unratified terms enforced as law
        # report correct translations as defects.
        lock = bool(args.get("lock"))
        terms, skipped = {}, 0
        for row in rows:
            if len(row) <= max(source_index, target_index):
                skipped += 1
                continue
            term = str(row[source_index]).strip()
            rendering = str(row[target_index]).strip()
            if not term or not rendering:
                skipped += 1
                continue
            terms[term] = {
                "translation": rendering, "type": "other", "tier": 1,
                "locked": lock,
                "source": f"client term sheet {sheet.name} "
                          f"({date.today().isoformat()})"}
        if not terms:
            return f"error: no usable rows in {sheet.name}"

        out_dir = (self._confine(str(args["out_dir"])) if args.get("out_dir")
                   else self.project_root / "40-reference" / "glossary")
        out = out_dir / f"glossary_terms.{locale}.json"
        emit_rag_json(terms, out, game=intake.game, locale=locale,
                      source_lang=intake.source_lang)
        return json.dumps({
            "status": "complete", "terms": len(terms), "skipped": skipped,
            "locked": lock, "path": str(out),
            "next": (
                "This termbase is written and the T1 terminology check "
                "enforces it — locked or not. `locked` records that a "
                "HUMAN ratified the rendering: unlocked terms are checked "
                "for term violations, but the T2 cross-corpus consistency "
                "check speaks only for locked ones. "
                + ("Terms are LOCKED, so both checks apply."
                   if lock else
                   "These are UNLOCKED, so T2 consistency will skip them "
                   "— lock them once the client's renderings are "
                   "confirmed.")
                + " It is already at the per-locale path the pipeline "
                  "resolves; no promote step is needed.")}, ensure_ascii=False)

    def _t_lqa_report(self, args: dict) -> str:
        """Build the client deliverable from a stored LQA report.

        The audit was reachable from chat and the deliverable was not, so
        every run ended with the operator dropping to a shell — which is
        also where the locale and attempt mistakes happened, because the
        CLI's guard rails were the only ones and they were easy to skip
        past with --force.

        Same rules as `orbit8 lqa report`: the report is found by NAME
        across attempts, a locale disagreement is refused rather than
        shipped, and the xlsx lands in 30-deliverables/<date>-lqa-report/.
        """
        import json as json_mod
        from datetime import date

        from .bug_report import (build_suggestions, deliverable_slug,
                                 load_locations, locale_in_name,
                                 safe_filename_part, target_language_of,
                                 write_bug_report_xlsx, write_tech_summary)
        from .schemas import LQAReport

        name = str(args.get("name") or "")
        if not name:
            return ("error: which audit? pass \"name\" — "
                    + self._known_report_names())
        artifact = f"lqa_report.{name}"
        attempt = self.job.store.find_attempt(5, artifact)
        if attempt is None:
            return (f"error: no LQA report named {name!r}. "
                    + self._known_report_names())
        report = self.job.store.read(5, artifact, LQAReport,
                                     attempt=attempt)
        intake = self.job.store.read(0, "intake", IntakeBrief)

        # Refuse a mislabelled deliverable. The client already has the
        # file by the time anyone notices, so this is the one place where
        # stopping beats shipping.
        warnings = []
        named = locale_in_name(name, intake.target_locales)
        if named and named != report.locale:
            warnings.append(
                f"the audit is named {name!r} but its stored locale is "
                f"{report.locale!r}: it was SCORED against {report.locale} "
                f"rules, so its findings do not describe {named}")
        locations = None
        if args.get("locations_from"):
            loc_path = self._confine_read(str(args["locations_from"]))
            if not loc_path.exists():
                return f"error: no locations file at {loc_path}"
            loc_lang = target_language_of(loc_path)
            if loc_lang and loc_lang != report.locale:
                warnings.append(
                    f"locations_from is a {loc_lang} export but the report "
                    f"is {report.locale}")
            locations = load_locations(loc_path)
        if warnings and not args.get("force"):
            return json.dumps(
                {"status": "refused", "name": name,
                 "report_locale": report.locale, "warnings": warnings,
                 "advice": "Tell the operator VERBATIM and stop. A "
                           "mislabelled bug report cannot be recalled. "
                           "Re-run the audit with the right --locale, or "
                           "pass force:true only if the operator "
                           "explicitly confirms the stored locale is "
                           "correct."}, ensure_ascii=False)

        suggestions = {}
        if not args.get("no_suggestions") and not self.dry_run:
            suggestions = build_suggestions(
                self.provider, report.items, game=intake.game,
                source_lang=intake.source_lang, locale=report.locale,
                glossary=self.job._glossary(report.locale),
                style_brief=self.job._style_or_none())

        project_root = self.job.store.root.resolve().parent
        if args.get("out_dir"):
            # `_confine` RAISES on an escape; every other tool turns that
            # into a message the model can act on rather than a traceback.
            try:
                out_dir = self._confine(str(args["out_dir"]))
            except Exception as err:
                return f"error: {err}"
        else:
            stamp = str(args.get("timestamp")
                        or date.today().strftime("%Y%m%d"))
            out_dir = (project_root / "30-deliverables"
                       / f"{stamp}-lqa-report")
        out_dir.mkdir(parents=True, exist_ok=True)

        slug = deliverable_slug(intake.game)
        tag_part = safe_filename_part(str(args.get("tag") or ""))
        tag = f".{tag_part}" if tag_part else ""
        xlsx = out_dir / f"{slug}_Bug_Report_{report.locale}{tag}.xlsx"
        summary = out_dir / f"{slug}_LQA_Summary_{report.locale}{tag}.md"
        split_path = (self.job.store.stage_dir(5, attempt)
                      / f"split_summary.{name}.json")
        split_counts = (json_mod.loads(
            split_path.read_text(encoding="utf-8"))["split"]
            if split_path.exists() else None)
        count = write_bug_report_xlsx(
            report, xlsx, suggestions=suggestions, game=intake.game,
            locations=locations)
        write_tech_summary(report, summary, game=intake.game,
                           split_counts=split_counts,
                           suggestions_count=len(suggestions))
        # Count what the workbook actually carries, not what the Repair
        # agent returned: the reviewer's own suggested_fix fills the
        # column too, and reporting only the agent's total made a useful
        # report look empty.
        reviewer_fixes = sum(
            1 for item in report.items for vf in item.findings
            if vf.finding.suggested_fix and item.uid not in suggestions)
        return json.dumps({
            "status": "complete", "name": name, "locale": report.locale,
            "attempt": attempt, "bug_rows": count,
            "repair_agent_suggestions": len(suggestions),
            "reviewer_suggestions": reviewer_fixes,
            "block_ship": report.block_ship,
            "by_severity": report.by_severity,
            "xlsx": str(xlsx), "summary": str(summary),
            "warnings": warnings}, ensure_ascii=False)

    def _known_report_names(self) -> str:
        """Available audit names — the only thing that makes a wrong
        `name` recoverable without leaving chat."""
        names = self.job.store.artifact_names(5)
        found = sorted(n.split("lqa_report.", 1)[1] for n in names
                       if n.startswith("lqa_report."))
        if not found:
            return "no audits have been run yet (use lqa_run first)"
        return "available: " + ", ".join(found)

    def _t_lqa_smoke(self, args: dict) -> str:
        """Pre-flight an audit before spending a batch on it.

        Cheap enough that there is no reason to skip it, and it catches
        the failure class that a full audit reports as a flood of genuine
        findings: a wrong resolved locale, a glossary that loaded for
        another language, or one that did not load at all.
        """
        from .external_lqa import smoke_audit

        pairs = self._confine_read(str(args.get("pairs", "")))
        if not pairs.exists():
            return f"error: no pairs file at {pairs}"
        locale = str(args.get("locale") or "")
        intake = self.job.store.read(0, "intake", IntakeBrief)
        if locale and locale not in intake.target_locales:
            return (f"error: {locale!r} is not a target locale of this job "
                    f"({', '.join(intake.target_locales)})")
        size = int(args.get("size") or 5)
        provider = None if self.dry_run else self.provider
        result = smoke_audit(self.job, provider, pairs, size=size,
                             locale=locale or None)
        return result.model_dump_json(exclude_none=True)

    def _t_lqa_run(self, args: dict) -> str:
        """Audit a bilingual JSONL through the full tier cascade.

        `scan_po` reads .po only, so an agent that had just produced
        `pairs_en-ja.jsonl` with `standardize` had nowhere to take it —
        the cascade existed in the CLI and not in the tool set, which
        made the conversion a dead end. This is the same
        `run_external_lqa` the CLI calls: T1 mechanical → T2 consistency
        → T3 semantic → verifier, attempt-versioned under s5.
        """
        from .external_lqa import run_external_lqa

        pairs = self._confine_read(str(args.get("pairs", "")))
        if not pairs.exists():
            return f"error: no pairs file at {pairs}"
        locale = str(args.get("locale") or "")
        intake = self.job.store.read(0, "intake", IntakeBrief)
        if locale and locale not in intake.target_locales:
            return (f"error: {locale!r} is not a target locale of this job "
                    f"({', '.join(intake.target_locales)})")
        deterministic = bool(args.get("deterministic_only"))
        provider = None if (deterministic or self.dry_run) else self.provider
        # Name the run after the locale so several audits coexist: one
        # report per language pair is what the cascade produces, and
        # overwriting them would lose every earlier locale's findings.
        name = str(args.get("name") or f"{locale or 'audit'}-audit")
        try:
            report = run_external_lqa(
                self.job, provider, pairs, name=name,
                deterministic_only=deterministic or provider is None,
                locale=locale or None)
        except Exception as err:
            return f"error: {type(err).__name__}: {err}"
        # Say WHICH glossary was used, and say so when there was none.
        # Without this, "no terminology findings" is ambiguous between
        # "the translations are clean" and "the terminology check never
        # had any terms" — and the second reads as a clean bill of health.
        # `scan_po` already reports this; the omission here was an
        # inconsistency, not a decision.
        #
        # Counted from `report.locale`, not the `locale` argument: when
        # the caller omits it the cascade resolves one from the pairs
        # file, and counting the argument reported 0 terms enforced for a
        # run that enforced a full termbase.
        glossary = self.job._glossary(report.locale)
        enforced = len(glossary.locked_map()) if glossary else 0
        return json.dumps({
            "status": "complete", "name": name, "locale": report.locale,
            "glossary_terms_enforced": enforced,
            "checked": report.checked,
            "flagged_strings": report.flagged_strings,
            "findings_total": report.findings_total,
            "by_severity": report.by_severity,
            "by_bug_type": report.by_bug_type,
            "next": (
                (f"NO GLOSSARY was loaded for {locale or 'this locale'}, so "
                 f"the terminology check had nothing to enforce — report "
                 f"that plainly rather than as a clean result. Build one "
                 f"with glossary_from_sheet. "
                 if enforced == 0 else
                 f"{enforced} glossary term(s) were enforced. ")
                + f"Audit '{name}' is DONE — do not re-run it. "
                  f"`orbit8 lqa report` turns it into a client xlsx.")},
            ensure_ascii=False)

    def _t_scan_po(self, args: dict) -> str:
        from .po_scan import scan_po
        from .project_paths import resolve_glossary
        po_path = self._confine(str(args.get("po", "")))
        glossary, notes = resolve_glossary(
            hint=(self._confine(str(args["glossary"]))
                  if args.get("glossary") else None),
            start=po_path)
        deterministic = bool(args.get("deterministic_only"))
        provider = None if (deterministic or self.dry_run) else (
            self.provider_factory(str(args.get("locale", "en")))
            if self.provider_factory else self.provider)
        result = scan_po(
            po_path, glossary,
            self._confine(str(args.get("out_dir", ""))),
            provider=provider, game=str(args.get("game", "")),
            locale=str(args.get("locale", "en")),
            source_lang=str(args.get("source_lang", "zh-CN")),
            deterministic_only=deterministic or provider is None)
        report = result.report
        return json.dumps(
            {"glossary_used": str(glossary) if glossary else None,
             "glossary_notes": notes,
             "checked": report.checked,
             "flagged_strings": report.flagged_strings,
             "findings_total": report.findings_total,
             "by_severity": report.by_severity,
             "by_bug_type": report.by_bug_type,
             "cascade_ledger": report.cascade_ledger,
             "block_ship": report.block_ship,
             "inconsistent_sources": len(result.inconsistent),
             "suggestions": len(result.suggestions),
             **result.outputs}, ensure_ascii=False)

    def _t_add_glossary_terms(self, args: dict) -> str:
        from datetime import datetime
        from .glossary_edit import TermEdit, edit_glossary_file
        edits = [TermEdit(zh=str(zh), en=str(en))
                 for zh, en in dict(args.get("terms") or {}).items()]
        if not edits:
            return "error: no terms given"
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        _g, result, backup = edit_glossary_file(
            self._confine(str(args.get("glossary", ""))), edits,
            origin=str(args.get("origin")
                       or f"operator {datetime.now():%Y-%m-%d}"),
            force=bool(args.get("force")), backup_stamp=stamp)
        return json.dumps(
            {"added": result.added, "aliased": result.aliased,
             "overwritten": result.overwritten,
             "retired": result.retired, "unchanged": result.unchanged,
             "conflicts": result.conflicts, "flagged": result.flagged,
             "backup": str(backup) if backup else None},
            ensure_ascii=False)

    def _t_extract_glossary(self, args: dict) -> str:
        from .glossary_update import TermDecision, load_decisions_xlsx
        from .term_extract import (extract_glossary,
                                   write_extraction_outputs)
        po_paths = [self._confine(str(p))
                    for p in (args.get("po") or [])]
        out_dir = self._confine(str(args.get("out_dir", "")))
        decisions = (load_decisions_xlsx(
            self._confine(str(args["decisions"])))
            if args.get("decisions") else [])
        for zh, en in dict(args.get("terms") or {}).items():
            decisions.append(TermDecision(zh=str(zh), en=str(en)))
        # The LLM filter is opt-in; without it extraction is fully
        # deterministic and needs no provider at all.
        provider = (self._locale_provider(args)
                    if args.get("llm_filter") else None)
        result = extract_glossary(
            po_paths, decisions, provider=provider,
            min_freq=int(args.get("min_freq", 3)),
            game=str(args.get("game", "")),
            locale=str(args.get("locale", "en")))
        write_extraction_outputs(result, out_dir)
        return json.dumps(
            {"stats": result.stats,
             "review_xlsx": str(Path(str(out_dir))
                                / "extract_review.xlsx"),
             "glossary_json": str(Path(str(out_dir))
                                  / "glossary_terms.json"),
             "conflicts": result.conflicts[:8],
             "violations": result.violations[:8],
             "needs_en": result.needs_en[:8]}, ensure_ascii=False)

    def _t_compare_po(self, args: dict) -> str:
        from .po_compare import compare_po, write_compare_report
        old = self._confine(str(args.get("old", "")))
        new = self._confine(str(args.get("new", "")))
        result = compare_po(old, new)
        payload = {"counts": result.counts(),
                   "needs_attention": result.needs_attention,
                   "translation_lost": result.translation_lost[:10],
                   # EVERY source edit, not only the stale ones. A count
                   # with no keys cannot answer "which entry changed?" —
                   # the model is left to hunt the report file on disk and
                   # guess, which is how a correct answer ends up
                   # indefensible.
                   "source_changed": result.source_changed[:10],
                   "stale_translations": [
                       e for e in result.source_changed
                       if e.get("stale")][:10],
                   "work_summary": result.work_summary()}
        if args.get("out_dir"):
            md = write_compare_report(
                result, self._confine(str(args["out_dir"])))
            payload["report"] = str(md)
        return json.dumps(payload, ensure_ascii=False)

    def _t_deliver_po(self, args: dict) -> str:
        from .memory import TranslationMemory
        from .po_patch import deliver_from_review
        review = self._confine(str(args.get("review", "")))
        po_files = [self._confine(str(f))
                    for f in args.get("po_files", [])]
        if not po_files:
            return "error: no po_files given"
        project_root = self.job.store.root.resolve().parent
        out_dir = (self._confine(str(args["out_dir"]))
                   if args.get("out_dir")
                   else project_root / "30-deliverables")
        intake = self.job.store.read(0, "intake", IntakeBrief)
        # Same guard as `standardize`: never guess the locale when several
        # are configured. This wrote every delivery's renderings into
        # target_locales[0]'s translation memory, so a ja delivery under a
        # zh-CN-first intake poisoned the zh-CN TM with Japanese.
        locale = str(args.get("locale") or "")
        if not locale:
            if len(intake.target_locales) != 1:
                return (f"error: this job has "
                        f"{len(intake.target_locales)} target locales "
                        f"({', '.join(intake.target_locales)}); pass "
                        f'"locale" to say which one this delivery is for')
            locale = intake.target_locales[0]
        if locale not in intake.target_locales:
            return (f"error: {locale!r} is not a target locale of this job "
                    f"({', '.join(intake.target_locales)})")
        report = deliver_from_review(
            review, po_files, out_dir,
            timestamp=(str(args["timestamp"])
                       if args.get("timestamp") else None),
            tm=TranslationMemory(self.job.store.tm_path()),
            locale=locale)
        return json.dumps(
            {"counts": report.counts(), "outputs": report.outputs,
             "report": f"{report.delivery_dir}/DELIVERY_REPORT.md",
             "blocked": report.blocked,
             "sanity": {name: {"verdict": r["verdict"],
                               "errors": r["error_details"][:5]}
                        for name, r in report.sanity.items()},
             "relabeled": report.relabeled,
             "undecided": report.undecided[:10],
             "unmatched": report.unmatched[:10],
             "conflicts": report.conflicts[:10],
             "inconsistent": report.inconsistent[:10]}, ensure_ascii=False)

    def _t_analyze(self, args: dict) -> str:
        from .analysis import analyze_corpus, labels_from_run_dbs
        from .ingest import ingest_any
        files = [self._confine(str(f)) for f in args.get("files", [])]
        if not files:
            return "error: no files given"
        fallback = self.job._adapter_fallback(self.provider, self.dry_run)
        records = []
        for file in files:
            records.extend(ingest_any(file, fallback=fallback))
        labels = labels_from_run_dbs(self.job.store.job_dir / "runs")
        provider = (self.provider if args.get("classify")
                    and not self.dry_run else None)
        report = analyze_corpus(records, labels=labels, provider=provider)
        return report.model_dump_json()

    # -------------------------------------------------------------- loop

    def _tools(self) -> Dict[str, Callable[[dict], str]]:
        """The tool registry — THE list of things this agent can do.

        Hoisted out of `turn()` so it is a single source of truth: the
        skill-doc loader validates every `tools:` entry against this map
        (PLAN §8), and a doc naming a capability that does not exist fails
        at load instead of sending the agent hunting for it. A second copy
        of this list would let the two drift apart silently, which is the
        exact failure mode skill docs are supposed to stop having.
        """
        tools = {"status": self._t_status, "next_step": self._t_next_step,
                "approve": self._t_approve,
                "read_artifact": self._t_read_artifact,
                "list_artifacts": self._t_list_artifacts,
                "job_files": self._t_job_files,
                "flagged": self._t_flagged,
                "list_files": self._t_list_files,
                "inspect_file": self._t_inspect_file,
                "standardize": self._t_standardize,
                "analyze": self._t_analyze,
                "compare_po": self._t_compare_po,
                "deliver_po": self._t_deliver_po,
                "update_glossary": self._t_update_glossary,
                "extract_glossary": self._t_extract_glossary,
                "add_glossary_terms": self._t_add_glossary_terms,
                "translate_po": self._t_translate_po,
                "scan_po": self._t_scan_po,
                "lqa_smoke": self._t_lqa_smoke,
                "lqa_report": self._t_lqa_report,
                "lqa_run": self._t_lqa_run,
                "glossary_from_sheet":
                    self._t_glossary_from_sheet,
                "read_skill": self._t_read_skill,
                "list_skills": self._t_list_skills,
                "record_unmet": self._t_record_unmet}
        from .actions import ACTIONS
        tools.update({name: self._action_tool(name) for name in ACTIONS})
        return tools

    @classmethod
    def tool_names(cls) -> frozenset:
        """Tool names without needing a live session (for the loader and
        its tests). Derived from the same method the agent uses, via a
        throwaway instance-free introspection of the handler prefix, plus
        every job action (#94)."""
        from .actions import ACTIONS
        return frozenset(
            name[3:] for name in dir(cls) if name.startswith("_t_")
        ) | frozenset(ACTIONS)

    def _action_tool(self, name: str) -> Callable[[dict], str]:
        """A job action as a chat tool: the same `actions.run` the web's
        buttons call."""
        from . import actions

        def handler(args: dict) -> str:
            ctx = (self.action_context() if self.action_context else
                   actions.ActionContext(
                       by=self.operator,
                       factory=(self.provider_factory or
                                (lambda _loc: self.provider))))
            try:
                result = actions.run(name, self.job, args, ctx)
            except actions.ActionError as err:
                return f"error: {err}"
            return actions.tool_result(result)

        return handler

    # ------------------------------------------------- the work provider

    def work_model(self) -> str:
        """What stage steps and tools currently run on, as `name/model`.

        Reported rather than inferred: the factory is a callable, so this
        is the only honest way to answer "what will the next batch use?"
        """
        if self.provider_factory is None:
            return f"{self.provider.name}/{self.provider.model}"
        sample = self.provider_factory("en")
        return f"{sample.name}/{sample.model}"

    def set_work_model(self, factory) -> str:
        """Rebind what stage executors and tools run on. Operator-only.

        Deliberately NOT a tool. The agent choosing its own model would
        make `model_fingerprint` record a decision no human took, and cost
        would lose its ceiling for the same reason `route` is code rather
        than a prompt (design §7). The chat agent's OWN reasoning model is
        also untouched here — a session that changed its mind halfway
        would be answering from two different behaviours with nothing in
        the transcript to say where the seam was.

        Callers must pass a factory that has ALREADY constructed a
        provider successfully, so a bad model id or a missing key fails at
        the prompt rather than three hours into a batch.
        """
        before = self.work_model()
        self.provider_factory = factory
        after = self.work_model()
        # The trace is what a post-mortem reads to explain why two
        # artifacts from one session carry different fingerprints.
        self._trace("work_model", before=before, after=after)
        return after

    def _playbook(self) -> Optional[str]:
        """The stage playbook for the CURRENT derived stage (PLAN §8).

        Keyed on `job.derive()`, so the agent gets the playbook for the
        stage the artifact tree says it is in — it cannot request another
        stage's guidance by rephrasing. Failures are swallowed: a playbook
        is guidance layered over a working system, and a missing or broken
        doc must never take a session down.
        """
        if self.skills is None:
            return None
        try:
            stage = self.job.derive()
            skill = self.skills.for_stage(stage.phase, stage.gate)
            return skill.prompt_section() if skill else None
        except Exception:                      # pragma: no cover - guard
            return None

    def _task_block(self) -> Optional[str]:
        """Where the job actually is, from the artifact tree.

        Tier 1 — outranks even this turn's evidence, because a large tool
        result must never be able to push out the agent's knowledge of
        which stage it is in. An agent that forgets the stage calls the
        wrong stage's actions, and does it confidently.
        """
        try:
            stage = self.job.derive()
        except Exception:                      # pragma: no cover - guard
            return None
        line = f"[job state] phase={stage.phase} action={stage.action}"
        if stage.gate:
            line += (f" — WAITING on {stage.gate} "
                     f"({GATE_NAMES.get(stage.gate, '')}); only a human "
                     f"approval clears it")
        if stage.target:
            line += f" locale={stage.target}"
        facts = self._job_facts()
        return line + ("\n" + facts if facts else "")

    def _glossary_facts(self) -> List[str]:
        """Client glossary files (#143): how each was read, its trust, and
        whether it holds G1 up."""
        from . import glossary_files
        if not any(e["kind"] == "glossary"
                   for e in self.job.references().entries()):
            return []
        out = []
        for name, d in glossary_files.describe(self.job).items():
            occurs = d.get("occurs") or {}
            out.append(
                f"[job facts] client glossary {name.split('/', 1)[1]}: "
                + ("ignored" if d["ignored"] else d["status"])
                + (f", {sum(d['counts'].values())} terms used as {d['trust']}"
                   if d["status"] == "ok" and not d["ignored"] else "")
                + (f", {occurs['found']}/{occurs['terms']} occur in the source"
                   if occurs else "")
                + (f", {d['dnt']} kept untranslated" if d.get("dnt") else "")
                + (f", {d['forbidden']} forbidden renderings"
                   if d.get("forbidden") else "")
                + (f", {len(d['conflicts'])} conflict with another file"
                   if d.get("conflicts") else "")
                + (f"; blocks G1: {d['reason']} (set_glossary_file to ignore)"
                   if d.get("blocks_g1") else ""))
        return out

    def _extraction_facts(self) -> List[str]:
        """How the glossary proposals were found (#143): whole-corpus
        candidates, how many the terminologist judged and kept."""
        from .schemas import GlossaryDelta
        store = self.job.store
        if not store.exists(3, "glossary_delta"):
            return []
        delta = store.read(3, "glossary_delta", GlossaryDelta)
        s = delta.stats
        if not s:
            return []
        conflicts: Dict[str, int] = {}
        for c in delta.conflicts:
            conflicts[c.issue] = conflicts.get(c.issue, 0) + 1
        return [
            f"[job facts] glossary extraction: {s.get('mined', 0)} candidate "
            f"terms mined from all {s.get('strings', 0)} unique strings; the "
            f"terminologist judged the strongest {s.get('judged', 0)} and "
            f"kept {s.get('kept', 0)}"
            + (f"; {s['left_out']} weaker candidates were not judged"
               if s.get("left_out") else "")
            + (f"; {s['unanswered']} went unanswered after asking twice"
               if s.get("unanswered") else "")
            + (f"; {s['untranslated']} kept terms lack a rendering for some "
               "language" if s.get("untranslated") else "")
            + ("; for review at G1: " + ", ".join(
                f"{n} {issue}" for issue, n in sorted(conflicts.items()))
               if conflicts else "")]

    def _tm_facts(self) -> List[str]:
        """Earlier-translations (TM) files (#142): how each was read, what
        it covers, the agent's recommendation and the level in use."""
        from . import tm_files
        if not any(e["kind"] == "tm" for e in self.job.references().entries()):
            return []
        out = []
        for name, d in tm_files.describe(self.job).items():
            cov = d.get("coverage") or {}
            rec = d.get("recommended") or {}
            out.append(
                f"[job facts] TM file {name.split('/', 1)[1]}: {d['status']}"
                + (f" ({d['error']})" if d.get("error") else "")
                + (f", {sum(d['counts'].values())} pairs, matches "
                   f"{cov.get('matched', 0)}/{cov.get('strings', 0)} strings, "
                   f"{cov.get('clashes', 0)} break locked glossary terms"
                   if d["status"] == "ok" else "")
                + (f"; recommended {rec['level']}: {rec['reason']}"
                   if rec else "")
                + (f"; set to {d['trust']} by {d.get('trust_by') or 'someone'}"
                   if d.get("trust") else
                   "; level not confirmed by a person (set_tm_file)"
                   if d["status"] == "ok" else ""))
        return out

    def _job_facts(self) -> str:
        """What this job's data looks like (#94), so a request like
        "re-classify" has something concrete to refer to: how strings
        were typed, LQA coverage and findings per language, open gaps,
        and whether a background run is going. A few lines; never fails
        the turn."""
        try:
            from . import gaps as gp
            facts = gp.stage_facts(self.job)
            lines = []
            ctx = facts.get("CONTEXT")
            if ctx:
                by = ", ".join(f"{k} {v}" for k, v in ctx["by_source"].items())
                types = ", ".join(f"{k} {v}" for k, v in ctx["by_type"].items())
                lines.append(f"[job facts] string types ({ctx['strings']} "
                             f"strings) decided by: {by}; types: {types}")
                # #165: why the AI, not a folder, typed these strings
                from .source_analysis import switch_lines
                lines += [f"[job facts] {line}"
                          for line in switch_lines(self.job)]
            for loc, r in (facts.get("LQA") or {}).get("locales", {}).items():
                sev = ", ".join(f"{n} {k}" for k, n in r["by_severity"].items())
                lines.append(
                    f"[job facts] LQA {loc}: attempt {r['attempt']}, checked "
                    f"{r['checked']}/{r['segments_total']}, AI-reviewed "
                    f"{r.get('ai_reviewed', '?')}, {r['findings']} findings"
                    + (f" ({sev})" if sev else ""))
            from . import existing_translations as et
            held = et.summary(self.job)
            if held:
                chosen = et.choice(self.job)
                lines.append("[job facts] source files already hold "
                             "translations: " + "; ".join(
                                 f"{h['file']} {h['count']}/{h['of']} in "
                                 f"{h['locale'] or 'an unknown language'}"
                                 for h in held)
                             + (f"; operator chose {chosen['use']} for "
                                f"{chosen['locale']}" if chosen else
                                "; nobody has chosen what to do with them "
                                "(use_existing_translations)"))
            lines += self._tm_facts()
            lines += self._glossary_facts()
            lines += self._extraction_facts()
            from . import drops as dr
            waiting_drop = dr.open_drop(self.job)
            if waiting_drop is not None:
                c = dr.describe(self.job, waiting_drop,
                                sample=0)["summary"]["counts"]
                lines.append(f"[job facts] a new version of the sources "
                             f"(drop {waiting_drop}) waits for review: "
                             + ", ".join(f"{v} {k}" for k, v in c.items())
                             + " (confirm_drop; corrections on Source files)")
            from . import drop_apply
            queued = dr.waiting(self.job)
            if queued is not None:
                why = drop_apply.why_waiting(self.job)
                lines.append(f"[job facts] source version {queued} is "
                             f"confirmed; "
                             + (why if why else "it applies as the "
                                "pipeline's next step"))
            line = drop_apply.summary_line(self.job)
            if line:
                lines.append(f"[job facts] this round is {line}")
            from . import intake_review
            unread = intake_review.waiting(self.job)
            if unread:
                lines.append("[job facts] source files that need an intake "
                             "script checked by a person before the job can "
                             "start: " + "; ".join(unread)
                             + " (write_intake_script, then "
                               "confirm_intake_script)")
            open_gaps = gp.compute(self.job)
            lines.append("[job facts] open gaps: " + (", ".join(
                f"{g['kind']}{' ' + g['locale'] if g['locale'] else ''} "
                f"{g['count']}" for g in open_gaps) or "none"))
            from .job_languages import nonstandard
            wrong = nonstandard(self.job)
            if wrong:
                lines.append("[job facts] language codes that are not "
                             "standard: " + "; ".join(wrong)
                             + " (set_languages can standardize them)")
            if self.action_context and self.action_context().running:
                lines.append("[job facts] a background run is in progress "
                             "(see the job page); job actions must wait")
            return "\n".join(lines)
        except Exception:                      # pragma: no cover - guard
            return ""

    def _intent_skills(self, user_msg: str) -> List[str]:
        """Operation skills matching the request, by their own triggers or
        their action's synonyms (#94)."""
        if self.skills is None:
            return []
        try:
            stage = self.job.derive()
            current = self.skills.for_stage(stage.phase, stage.gate)
            return [skill.prompt_section()
                    for skill in self.skills.for_request(
                        user_msg, action_words=action_words())
                    if skill is not current]
        except Exception:                      # pragma: no cover - guard
            return []

    def _skill_index(self) -> Optional[str]:
        if self.skills is None or not self.skills.skills:
            return None
        return ("[skills — open one with read_skill]\n"
                + "\n".join(self.skills.index()))

    def _t_read_skill(self, args: dict) -> str:
        """One skill's guide, by name (#94): how the agent picks a guide by
        meaning when no trigger word in the request matched."""
        name = str(args.get("name") or "")
        skill = self.skills.by_name(name) if self.skills else None
        if skill is None:
            names = self.skills.names() if self.skills else []
            return f"error: no skill {name!r}; available: {', '.join(names)}"
        return skill.prompt_section()

    def _t_record_unmet(self, args: dict) -> str:
        """Log a request nothing can do correctly (#100), so gaps are seen
        by the team instead of ending in a near-miss or a dead end."""
        from . import unmet
        try:
            stage = self.job.derive()
            entry = unmet.record(
                self.job.store.job_dir, request=str(args.get("request") or ""),
                kind=str(args.get("kind") or ""),
                stage=str(getattr(stage, "value", stage) or ""),
                closest=str(args.get("closest") or ""),
                needed=str(args.get("needed") or ""),
                by=self.operator or "", job_id=self.job.store.job_id)
        except unmet.UnmetError as err:
            return f"error: {err}"
        return (f"recorded ({entry['kind']}). Now tell the operator what is "
                f"missing, what you can do instead (offer, don't run it), "
                f"and that the request is logged for the team.")

    def _t_list_skills(self, args: dict) -> str:
        if self.skills is None:
            return "no skills are loaded in this session"
        return "\n".join(self.skills.index())

    def _episodic_block(self, user_msg: str) -> Optional[str]:
        """What earlier sessions of THIS job did, when the request refers
        back to something. Scoped to the job directory — never across
        jobs (see episodic.py)."""
        if self.episodic is None:
            return None
        try:
            episodes = self.episodic.recall(user_msg,
                                            exclude=self.trace_path)
            return self.episodic.as_block_text(episodes) or None
        except Exception:                      # pragma: no cover - guard
            return None

    def build_context(self, user_msg: str,
                      evidence: Optional[Sequence[str]] = None):
        """Assemble one call's context under an owned token budget.

        This replaces three independent limits that never knew about each
        other — `history[-30:]`, a per-result `OBSERVATION_LIMIT`, and the
        reply's `max_tokens`. Their sum could reach ~50k tokens with
        nothing in the code aware of it.
        """
        # SYSTEM is passed to the provider as its own argument, so it must
        # NOT be rendered into this text — it would be sent twice. It still
        # occupies the model's window, so it is charged to the budget as a
        # reservation rather than a block. A budget that ignores the system
        # prompt is short by ~2.7k tokens on every call.
        blocks: List[Block] = []

        task = self._task_block()
        if task:
            blocks.append(Block(tier=TIER_TASK, text=task, label="job-state"))

        for index, item in enumerate(evidence or ()):
            blocks.append(Block(
                tier=TIER_EVIDENCE, text=item, label=f"evidence-{index}",
                trimmable=True, order=index))

        playbook = self._playbook()
        if playbook:
            blocks.append(Block(tier=TIER_PLAYBOOK, text=playbook,
                                label="playbook"))
        # #94: operation skills chosen by what the operator asked, in any
        # stage ("re-classify" at TESTING got the TESTING guide only), and
        # the index of all skills so one can be opened by meaning.
        for index, text in enumerate(self._intent_skills(user_msg)):
            blocks.append(Block(tier=TIER_PLAYBOOK, text=text,
                                label=f"skill-intent-{index}",
                                order=index + 1))
        skill_index = self._skill_index()
        if skill_index:
            blocks.append(Block(tier=TIER_PLAYBOOK, text=skill_index,
                                label="skill-index", order=10))

        recalled = self._episodic_block(user_msg)
        if recalled:
            blocks.append(Block(tier=TIER_EPISODIC, text=recalled,
                                label="episodic"))

        blocks.extend(history_blocks(self.history))
        blocks.append(Block(
            tier=TIER_EVIDENCE, order=10_000, label=REQUEST_LABEL,
            text=f"[operator] {user_msg}\nNext step — ONE JSON tool call:"))
        return self.assembler.assemble(blocks)

    def _transcript(self, user_msg: str,
                    evidence: Optional[Sequence[str]] = None) -> str:
        context = self.build_context(user_msg, evidence)
        if context.elisions:
            self._trace("context", tokens=context.tokens,
                        elisions=[e.describe() for e in context.elisions],
                        over_budget=context.over_budget)
        return context.text

    def _trace(self, event: str, **fields) -> None:
        """Append one JSONL record to the session trace. The trace is the
        debugging surface: what the model decided, with which arguments,
        and what the tool actually returned — never truncated the way the
        on_action console line is."""
        record = {"ts": datetime.now(timezone.utc).isoformat(
            timespec="seconds"), "turn": self.turn_no, "event": event,
            **fields}
        self.trace.append(record)
        if self.trace_path is None:
            return
        try:
            self.trace_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.trace_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False,
                                        default=str) + "\n")
        except OSError:
            pass                    # tracing must never break a session

    @staticmethod
    def _step_limit_reply(evidence: List[str]) -> str:
        """What was accomplished, and how to pick it up.

        The old message ("I hit the per-turn step limit... state is
        unchanged") was honest and useless: it named neither what the turn
        learned nor what to type next, so the operator restarted work the
        agent had already done. An unfinished turn should be RESUMABLE.
        """
        lines = ["I reached the per-turn step limit before finishing."]
        if evidence:
            lines.append("\nWhat I did:")
            for item in evidence:
                # Each entry reads "[tool] name({args}) -> observation".
                head = item[len("[tool] "):] if item.startswith("[tool] ") \
                    else item
                call, _, result = head.partition(" -> ")
                outcome = result.strip().replace("\n", " ")
                if outcome.startswith("error:"):
                    summary = outcome[:100]
                else:
                    summary = f"ok ({len(outcome)} chars)" if len(
                        outcome) > 120 else outcome[:120]
                lines.append(f"  {call[:90]} → {summary}")
        lines.append(
            "\nThe job state is unchanged beyond those steps. Say "
            '"continue" to resume, or narrow the request — asking for one '
            "file or one locale at a time keeps a turn well inside the "
            "limit.")
        return "\n".join(lines)

    def _finish(self, user_msg: str, evidence: List[str], reply: str,
                event: str, **fields) -> str:
        self._retire_evidence(evidence)
        self.history.append(("operator", user_msg))
        self.history.append(("orbit8", reply))
        self._trace(event, **fields)
        return reply

    @staticmethod
    def _confirmation_reply(observation: str) -> str:
        """The turn's answer once an action asks for confirmation."""
        body = observation.split("Tell the user:", 1)[-1]
        description = re.split(r" A Confirm button| They must confirm|"
                               r" \[token=", body)[0].strip()
        return (f"This needs your confirmation: {description}\n\n"
                f"Press **Confirm** below to run it, or tell me what to "
                f"change.")

    @staticmethod
    def _stopped_reply(evidence: List[str]) -> str:
        tools = [e[len("[tool] "):].split("(", 1)[0]
                 for e in evidence if e.startswith("[tool] ")]
        done = (" Done before stopping: " + ", ".join(tools) + "."
                if tools else "")
        return f"Stopped, as you asked.{done}"

    @staticmethod
    def _empty_reply_fallback(evidence: List[str]) -> str:
        """Readable answer when the model returns an empty `respond` twice."""
        tools = [e[len("[tool] "):].split("(", 1)[0]
                 for e in evidence if e.startswith("[tool] ")]
        if not tools:
            return ("I couldn't produce an answer to that. Please try "
                    "rephrasing the question.")
        return ("I looked into this (" + ", ".join(dict.fromkeys(tools))
                + ") but couldn't put together a clear answer. Please "
                "ask again, or narrow the question — for example, a "
                "specific stage or file.")

    def _retire_evidence(self, evidence: List[str]) -> None:
        """Move this turn's tool results down into history.

        Evidence is 'what happened THIS turn' — once the turn is answered
        it becomes conversation, and the next turn's tool results take the
        high tier. Without this every past turn's output would keep
        outranking the current one forever.
        """
        for item in evidence:
            self.history.append(("tool", item))
        evidence.clear()

    def turn(self, user_msg: str) -> str:
        """One operator message → tool calls → one reply."""
        self.turn_no += 1
        self._trace("operator", message=user_msg)
        tools = self._tools()
        pending_user = user_msg
        # THIS turn's tool results. They ride the EVIDENCE tier while the
        # turn is live — outranking history and trimmable under pressure —
        # and are demoted into history once the turn ends. Appending them
        # straight to history (as this loop used to) put the very thing the
        # model was called about into the lowest, non-trimmable tier.
        evidence: List[str] = []
        # (tool, args, error) -> how many times it has failed identically.
        repeats: Dict[tuple, int] = {}
        empty_retried = False
        for _ in range(max_steps_per_turn()):
            if self.stop_requested():
                return self._finish(user_msg, evidence,
                                    self._stopped_reply(evidence),
                                    "abort", reason="stopped")
            self.on_start("(thinking)", {})
            think_started = time.monotonic()
            call = complete_json(self.provider,
                                 SYSTEM + reply_rule(self.reply_language),
                                 self._transcript(pending_user, evidence),
                                 ToolCall,
                                 temperature=0.0, max_tokens=1200)
            self._trace("decide", tool=call.tool, args=call.args,
                        seconds=round(time.monotonic() - think_started, 2))
            if call.tool == "respond":
                # The answer sometimes arrives as args.message (live
                # 2026-11-17); treating it as empty cost a retry call.
                reply = (call.message or str(call.args.get("message") or "")
                         ).strip()
                if not reply and not empty_retried:
                    # One nudge: the model chose `respond` with no text.
                    empty_retried = True
                    self._trace("empty_respond", retry=True)
                    evidence.append(
                        "[system] Your last `respond` had an empty "
                        "message. Answer the operator now in plain "
                        "language, using the tool results above. If "
                        "nothing was found, say so.")
                    continue
                if not reply:
                    reply = self._empty_reply_fallback(evidence)
                self._retire_evidence(evidence)
                self.history.append(("operator", user_msg))
                self.history.append(("orbit8", reply))
                self._trace("respond", message=reply)
                return reply
            handler = tools.get(call.tool)
            started = time.monotonic()
            failed = None
            self._trace("tool_start", tool=call.tool, args=call.args)
            self.on_start(call.tool, call.args)
            if handler is None:
                observation = (f"error: unknown tool {call.tool!r}; "
                               f"valid: {sorted(tools)} or respond")
                failed = "unknown tool"
            else:
                since = outputs_mod.now()
                # Names, tags and dates become filenames; "/" or "../" in
                # one breaks the write or escapes its folder (issue #25).
                args = sanitize_tool_args(call.args)
                try:
                    observation = handler(args)
                except Exception as err:       # tool errors are data, not crashes
                    observation = f"error: {err}"
                    failed = f"{type(err).__name__}: {err}"
                if call.tool in outputs_mod.WRITING_TOOLS:
                    self._record_outputs(call.tool, args, observation,
                                         since)
            self._trace("tool", tool=call.tool, args=call.args,
                        result=observation, error=failed,
                        seconds=round(time.monotonic() - started, 2))
            # Say so when the tail is dropped. A silently clipped
            # observation is indistinguishable from a complete one, which
            # is how a model ends up describing content it never received.
            if len(observation) > OBSERVATION_LIMIT:
                observation = (
                    observation[:OBSERVATION_LIMIT]
                    + f"\n…[truncated: {len(observation) - OBSERVATION_LIMIT}"
                      f" more chars of this result were NOT shown. Do not "
                      f"describe what is not visible above; narrow the "
                      f"request or page with offset/limit.]")
            self.on_action(call.tool, observation)
            evidence.append(
                f"[tool] {call.tool}"
                f"({json.dumps(call.args, default=str)}) -> {observation}")
            # Asking for confirmation ends the turn: the button is the next
            # step, and only the person can take it. Left to the model, a
            # turn called the same action 14 times (2026-11-18), each call
            # minting a new token, so the repeat breaker below never saw
            # two identical results and no reply or button ever came.
            if observation.startswith("CONFIRMATION_REQUIRED"):
                return self._finish(
                    user_msg, evidence,
                    self._confirmation_reply(observation),
                    "respond", message="(awaiting confirmation)")

            # Circuit breaker. Re-issuing a call that just failed the same
            # way cannot succeed — the inputs are identical — so repeating
            # it only burns the step budget and ends in a generic
            # "step limit" message that hides the actual error. Observed:
            # 14 identical `status` calls against a missing job, ~70s, and
            # the operator never saw the error that explained it.
            # Tools report failure two ways: by raising (caught above into
            # `failed`) and by RETURNING an "error: …" string, which most
            # of them do. Counting only exceptions would leave the second
            # kind looping exactly as before.
            # Counting only FAILURES missed the worse loop: a tool that
            # succeeds identically every time. Twelve `list_files` calls
            # with the same args each returned valid JSON, so nothing
            # tripped — and the turn died at the step limit with a generic
            # message. Same call, same result, no new information, whether
            # or not it "worked".
            outcome = failed or (observation
                                 if observation.startswith("error:")
                                 else None)
            signature = (call.tool,
                         json.dumps(call.args, sort_keys=True, default=str),
                         outcome if outcome is not None else observation)
            repeats[signature] = repeats.get(signature, 0) + 1
            limit = (REPEAT_FAILURE_LIMIT if outcome is not None
                     else REPEAT_SUCCESS_LIMIT)
            if repeats[signature] >= limit:
                verb = ("failed the same way" if outcome is not None
                        else "returned the same result")
                reply = (
                    f"Stopping: `{call.tool}` {verb} "
                    f"{repeats[signature]} times and repeating it "
                    f"cannot change that.\n\n{observation}")
                self._retire_evidence(evidence)
                self.history.append(("operator", user_msg))
                self.history.append(("orbit8", reply))
                self._trace("abort", reason="repeated_call",
                            tool=call.tool, error=outcome)
                return reply
        reply = self._step_limit_reply(evidence)
        self._retire_evidence(evidence)
        self.history.append(("operator", user_msg))
        self.history.append(("orbit8", reply))
        self._trace("abort", reason="step_limit", steps=len(evidence))
        return reply
