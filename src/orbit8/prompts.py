"""Prompt text, kept outside this repository.

The public release ships the pipeline, not the prompts. Every instruction
the agents send to a model is looked up here by id; the wording itself
lives in a *prompt pack*: a folder of ``<prompt id>.md`` files named by
the ``ORBIT8_PROMPTS_DIR`` environment variable.

Without a pack (or for an id the pack does not hold) ``text`` returns a
short placeholder that names the prompt and its variables. The package
imports, the dry run and the tests work on placeholders; real model
output needs a pack. ``docs/PROMPTS.md`` lists every id, its variables
and what the prompt is for.

A pack file is plain text. ``{{name}}`` is replaced by the variable of
that name; nothing else is interpreted, so JSON braces, ``{0}``-style
placeholders and ``$VAR$`` can be written as they are.
"""
from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Dict, Optional, Tuple

ENV = "ORBIT8_PROMPTS_DIR"
_VAR = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")

#: prompt id -> (variables, purpose). The one list of what a pack holds.
CATALOG: Dict[str, Tuple[Tuple[str, ...], str]] = {
    # ---- shared sections
    "shared.preserve_rules": (
        (), "placeholder and markup preservation rule"),
    "shared.client_source_answers": (
        (), "heading for the client's answers about source strings"),
    "shared.report_language": (
        ("client_lang",), "which language free-text findings are written in"),
    "glossary.locked_header": (
        (), "heading of the locked-terms block of a glossary brief"),
    "glossary.preferred_header": (
        (), "heading of the unlocked-terms block of a glossary brief"),
    "glossary.forbidden_header": (
        (), "heading of the forbidden-renderings block of a glossary brief"),
    "glossary.notes": (
        (), "closing notes of a glossary brief (capitalization, inflection)"),
    "style_guide.instructions": (
        ("example_rule_id",), "how to follow and cite style-guide rules"),
    "json.repair": (
        ("problems",), "re-prompt after an answer failed validation"),
    # ---- stage agents (agents.py)
    "translator.system": (
        ("game", "source_lang", "target_lang"), "Translator system prompt"),
    "translator.domain.ui": ((), "Translator emphasis for UI strings"),
    "translator.domain.dialogue": ((), "Translator emphasis for dialogue"),
    "translator.domain.map": ((), "Translator emphasis for map names"),
    "translator.domain.item_desc": (
        (), "Translator emphasis for item and skill descriptions"),
    "translator.domain.system": (
        (), "Translator emphasis for system messages"),
    "translator.domain.marketing": (
        (), "Translator emphasis for marketing copy"),
    "translator.tm_examples": (
        (), "heading for similar earlier translations"),
    "translator.lead": (
        ("target_lang",), "lead-in to a batch of independent strings"),
    "translator.lead_conversation": (
        ("target_lang",), "lead-in to a batch that is one conversation"),
    "translator.revisions": (
        (), "how to revise strings whose source changed"),
    "repair.system": (
        ("game", "source_lang", "target_lang"), "Repair agent system prompt"),
    "critic.system": (
        ("source_lang", "target_lang"), "Critic (reviewer) system prompt"),
    "critic.taxonomy": ((), "bug taxonomy with severities"),
    "critic.style_violation": (
        (), "how a style-guide violation is filed as a finding"),
    "verifier.system": (
        ("source_lang", "target_lang"), "second-layer Verifier system prompt"),
    "context_analyst.system": ((), "style analyst system prompt"),
    "classifier.system": ((), "domain classifier system prompt"),
    "classifier.domain_guide": ((), "definition of each string domain"),
    "terminologist.system": (
        ("game", "genre"), "terminologist system prompt (term judgement)"),
    "terminologist.decided_terms": (
        (), "heading for terms that are already decided"),
    "market_analyst.system": ((), "market analyst system prompt"),
    "test_cases.system": ((), "test-case generator system prompt"),
    "test_cases.domain_rule": (
        ("domain",), "what the `domain` field of a test case holds"),
    "marketing_writer.system": (
        ("target_locale",), "marketing writer system prompt"),
    # ---- script-writing agents
    "adapter.system": ((), "ingest adapter writer system prompt"),
    "adapter.bilingual_system": (
        (), "bilingual (LQA) adapter writer system prompt"),
    "adapter.retry": ((), "instruction after an adapter attempt failed"),
    "glossary_import.review_system": (
        (), "glossary review-file converter system prompt"),
    "pair_reader.helpers": ((), "description of the sandbox helper module"),
    "pair_reader.system": (
        ("helpers",), "translation-pair reading script system prompt"),
    "pair_reader.review_system": (
        ("helpers",), "glossary-review reading script system prompt"),
    "intake.system": ((), "intake script writer system prompt"),
    "intake.job": (
        ("game", "file", "source_lang", "targets"),
        "what an intake script must extract for this job"),
    "task_loop.correction": (
        ("correction",), "a person's correction to a stored script"),
    "intake_wizard.system": (
        (), "project description to intake form system prompt"),
    # ---- source review, terms, rules, post-editing
    "source_checks.issues_system": (
        (), "source-text issue review system prompt"),
    "source_checks.naming_system": (
        (), "one-thing-several-names review system prompt"),
    "source_checks.rules_system": (
        (), "conflicting game-rule values review system prompt"),
    "term_extract.filter_system": (
        (), "mined term candidate filter system prompt"),
    "lqa_rules.system": (
        (), "reviewer's words to LQA rule system prompt"),
    "lqa_rules.guide": (
        ("types", "max_pattern"), "format of a custom LQA rule"),
    "pe.system": (
        ("max_suggestions",), "post-editing suggestion system prompt"),
    # ---- chat orchestrator
    "chat.system": ((), "chat orchestrator system prompt and tool guide"),
    "chat.vocabulary": (
        ("action_words",), "operator vocabulary, skills and action rules"),
    "chat.reply_language": (
        ("language",), "which language the chat answers in"),
}


class UnknownPrompt(KeyError):
    """A prompt id that is not in CATALOG (a typo, or a missing entry)."""


def prompts_dir() -> Optional[Path]:
    raw = os.environ.get(ENV)
    if not raw:
        return None
    path = Path(raw).expanduser()
    return path if path.is_dir() else None


@lru_cache(maxsize=None)
def _read(folder: str, prompt_id: str) -> Optional[str]:
    path = Path(folder) / f"{prompt_id}.md"
    try:
        return path.read_text(encoding="utf-8").strip("\n")
    except OSError:
        return None


def has_pack_text(prompt_id: str) -> bool:
    """Whether the prompt pack holds this prompt (False: a placeholder)."""
    folder = prompts_dir()
    return folder is not None and _read(str(folder), prompt_id) is not None


def placeholder(prompt_id: str, variables: Dict[str, object]) -> str:
    shown = "".join(f" {name}={value!r}" for name, value in variables.items())
    return f"[orbit8 prompt {prompt_id}{shown}]"


def text(prompt_id: str, **variables: object) -> str:
    """The prompt `prompt_id` with its variables filled in, from the
    prompt pack; a placeholder when there is no pack text for it."""
    if prompt_id not in CATALOG:
        raise UnknownPrompt(prompt_id)
    names = CATALOG[prompt_id][0]
    unknown = sorted(set(variables) - set(names))
    if unknown:
        raise TypeError(f"prompt {prompt_id} takes {names}, not {unknown}")
    folder = prompts_dir()
    template = _read(str(folder), prompt_id) if folder else None
    if template is None:
        return placeholder(prompt_id, variables)

    def fill(match: "re.Match[str]") -> str:
        name = match.group(1)
        if name not in variables:
            raise KeyError(f"prompt {prompt_id} uses {{{{{name}}}}} but "
                           f"the caller gave {sorted(variables)}")
        return str(variables[name])
    return _VAR.sub(fill, template)


__all__ = ["CATALOG", "ENV", "UnknownPrompt", "has_pack_text",
           "placeholder", "prompts_dir", "text"]
