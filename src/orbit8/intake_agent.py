"""Intake agent loop (#63, part 2 of #53): read → understand → write a
script → test it → deliver, or repeat with concrete feedback.

Replaces the source-file side of the old adapter writer, which saw the
first 4 KB of a file and was checked only for shape. Here the model gets:

- the job: game, source language, target languages, the file name, and
  the operator's own instruction when there is one;
- the structural profile (intake_checks.profile): sheets with rows from
  the top, middle and bottom, merged cells, the XML tag tree, line
  patterns;
- the built-in reader's proposal for each sheet, with its confidence;
- the intake skill and the 1–3 closest intake-script templates;
- on a retry, its previous script and the failed checks, naming rows.

Each script runs in the sandbox with the vetted parsers and the
`orbit8_read` helpers, twice (keys must be stable), and its output is
checked semantically (intake_checks.check_extraction). Only an
extraction that passes every check is delivered; a few model calls per
new layout at most (MAX_ATTEMPTS).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import intake_checks as ic
from . import source_formats as sf
from .codegen import AdapterRecord, layout_fingerprint
from .intake_helpers import HELPERS
from .llm import Provider, model_fingerprint
from .sandbox import run_sandboxed
from .schemas import SourceString
from . import prompts
from .task_loop import MAX_ATTEMPTS, Task, TaskFailed, run_task

MAX_TEMPLATES = 3

SYSTEM = prompts.text("intake.system")


@dataclass
class IntakeResult:
    record: AdapterRecord
    records: List[SourceString]
    report: ic.CheckReport
    fingerprint: str
    templates: List[str] = field(default_factory=list)
    prompts: List[str] = field(default_factory=list)


class IntakeFailed(TaskFailed):
    """No script passed the checks within the budget; the message is the
    last check feedback, which says what is still wrong."""

    def __init__(self, message: str):
        super().__init__(message, feedback=message)


def validate_records(stdout: str, file_ref: str) -> List[SourceString]:
    """Shape: a JSON list of {key, text, context?, max_len?}."""
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as err:
        raise ValueError(f"the output is not JSON: {err}") from None
    if not isinstance(data, list) or not data:
        raise ValueError("the output must be a non-empty JSON list; "
                         "use emit(records)")
    out = []
    for i, item in enumerate(data):
        if not isinstance(item, dict) or not isinstance(item.get("key"), str) \
                or not isinstance(item.get("text"), str):
            raise ValueError(f"item {i} is not {{key: str, text: str}}")
        max_len = item.get("max_len")
        out.append(SourceString(
            key=item["key"], text=item["text"],
            context=item.get("context") or None,
            max_len=max_len if isinstance(max_len, int) else None,
            file_ref=file_ref))
    return out


# ------------------------------------------------------------- context

def _proposals(path: Path, source_lang: str) -> str:
    if path.suffix.lower() not in sf.TABULAR:
        return ""
    lines = []
    for sheet, rows in sf.sheets_of(path).items():
        try:
            mapping, confidence, why = sf.propose_mapping(
                rows, sheet=sheet, source_lang=source_lang)
        except Exception as err:               # a proposal is only a hint
            lines.append(f"- sheet {sheet!r}: no proposal ({err})")
            continue
        lines.append(f"- sheet {sheet!r} ({confidence} confidence): header "
                     f"row {mapping.header_row}, key column "
                     f"{mapping.key!r}, source column {mapping.source!r}, "
                     f"context {mapping.context}"
                     + (f"; doubts: {'; '.join(why)}" if why else ""))
    return "\n".join(lines)


def choose_templates(info: Dict[str, Any], *, root=None,
                     tenant: str = "default") -> List[Tuple[str, str]]:
    """The closest intake-script templates for this file's kind (#56):
    [(template id, code)], at most MAX_TEMPLATES."""
    from .template_library import TemplateLibrary
    lib = TemplateLibrary(Path(root or "."), tenant)
    kind = info.get("kind")
    wanted = {"workbook": ["intake-header-below-banner", "intake-rows-filtered"],
              "xml": ["intake-xml-elements"],
              "text": ["intake-key-value-lines"]}.get(kind, [])
    out = []
    for tid in wanted[:MAX_TEMPLATES]:
        try:
            out.append((tid, lib.download(tid).data.decode("utf-8")))
        except Exception:
            continue
    return out


def _skill_text() -> str:
    from .skill_docs import default_skills_dir, parse_frontmatter
    path = default_skills_dir() / "operations" / "intake-adapter.md"
    try:
        return parse_frontmatter(path.read_text(encoding="utf-8"))[1].strip()
    except OSError:
        return ""


def build_prompt(path: Path, *, source_lang: str, targets: List[str],
                 game: str, instruction: str, info: Dict[str, Any],
                 templates: List[Tuple[str, str]], previous: Optional[str],
                 feedback: Optional[str]) -> str:
    parts = [
        prompts.text("intake.job", game=game, file=path.name,
                     source_lang=source_lang,
                     targets=", ".join(targets) or "other languages"),
    ]
    if instruction:
        parts.append(f"OPERATOR'S INSTRUCTION: {instruction}")
    parts.append("STRUCTURAL PROFILE:\n" + ic.profile_text(info))
    proposals = _proposals(path, source_lang)
    if proposals:
        parts.append("BUILT-IN READER'S PROPOSAL:\n" + proposals)
    skill = _skill_text()
    if skill:
        parts.append("SKILL:\n" + skill)
    for tid, code in templates:
        parts.append(f"TEMPLATE {tid}:\n{code}")
    if previous:
        parts.append("YOUR PREVIOUS SCRIPT:\n" + previous)
        parts.append("IT FAILED THESE CHECKS — fix exactly this, keep what "
                     "was right:\n" + (feedback or "unknown"))
    parts.append("Write the script now. Output ONLY the Python code.")
    return "\n\n".join(parts)


# ---------------------------------------------------------------- loop

def run_script(script: str, path: Path) -> List[SourceString]:
    result = run_sandboxed(script, Path(path), packages=True, helpers=HELPERS)
    if not result.ok:
        raise ValueError(f"the script failed (exit {result.returncode}"
                         f"{', timeout' if result.timed_out else ''}): "
                         f"{result.stderr[-800:]}")
    return validate_records(result.stdout, str(path))


def test_script(script: str, path: Path, source_lang: str
                ) -> Tuple[List[SourceString], ic.CheckReport]:
    """Run twice (stability) and check semantically."""
    first = run_script(script, path)
    second = run_script(script, path)
    report = ic.check_extraction(
        first, path=path, source_lang=source_lang, second_run=second,
        builtin=ic.builtin_reading(path, source_lang))
    return first, report


def write_adapter(provider: Provider, path: Path, *, source_lang: str,
                  targets: List[str], game: str = "", instruction: str = "",
                  root=None, tenant: str = "default",
                  max_attempts: int = MAX_ATTEMPTS,
                  start_from: Optional[str] = None,
                  correction: Optional[str] = None,
                  extra_templates: Optional[List[Tuple[str, str]]] = None
                  ) -> IntakeResult:
    """Intake on the shared task loop (task_loop.run_task). `start_from`
    is a stored script that no longer passes on this file: the model
    revises it instead of starting over."""
    path = Path(path)
    info = ic.profile(path)
    # the client's own confirmed scripts for similar files come first
    templates = (list(extra_templates or [])
                 + choose_templates(info, root=root, tenant=tenant)
                 )[:MAX_TEMPLATES]

    def prompt(previous: Optional[str], feedback: Optional[str]) -> str:
        return build_prompt(path, source_lang=source_lang, targets=targets,
                            game=game, instruction=instruction, info=info,
                            templates=templates, previous=previous,
                            feedback=feedback)

    task = Task(kind="intake", system=SYSTEM, prompt=prompt,
                attempt=lambda script: test_script(script, path, source_lang),
                max_attempts=max_attempts)
    try:
        # a stored script is only passed here when it already failed on
        # this file, so the loop always asks the model to revise it
        done = run_task(provider, task, start_from=start_from,
                        correction=correction)
    except TaskFailed as err:
        raise IntakeFailed(
            f"{path.name}: no intake script passed the checks in "
            f"{max_attempts} attempts. Still wrong:\n{err.feedback}") from None
    record = AdapterRecord(
        suffix=path.suffix, script=done.script, attempts=done.attempts,
        sample_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        record_count=len(done.output), layout=layout_fingerprint(path),
        checks=done.report.as_dict(),
        templates=[tid for tid, _ in templates])
    fingerprint = (done.fingerprint if done.fingerprint != "stored"
                   else model_fingerprint(provider, SYSTEM))
    return IntakeResult(record, done.output, done.report, fingerprint,
                        [tid for tid, _ in templates], done.prompts)
