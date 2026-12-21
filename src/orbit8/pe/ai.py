"""AI suggestions for one segment, on demand (stage 5 — docs/POST_EDITING.md
D17).

A plain completion call — not an orchestrator turn — that returns up to
three alternative translations, each with a one-line reason. Rules:

* **Only when an editor clicks.** Nothing here runs on page load; the
  assist endpoint never calls a model (a test enforces it).
* **Never applied automatically.** Suggestions are returned, QA-checked
  with the same Tier-1 gate LQA runs, and an editor chooses one.
* **Budgeted.** Tokens are counted per session and per user per day; a
  call is refused once either budget is spent.
* **Cached.** An identical request (same model, same prompt) returns the
  stored answer without calling the model or spending budget.

The prompt carries what a human post-editor would look at: the source
(and the original, for a pivot), the MT and the current target, the
glossary terms this string is subject to (rendered exactly as the
translator's prompt renders them), the style brief, neighbouring strings,
the best TM matches, the current QA findings, and the editor's own
instruction ("shorter", "more formal").
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import List, Optional

from pydantic import BaseModel, Field

from ..glossary import Glossary, render_brief
from .. import prompts
from ..llm import Provider, complete_json
from . import qa as pe_qa

MAX_SUGGESTIONS = 3
MAX_INSTRUCTION_CHARS = 300
#: Prompt version: part of the cache key, so changing the prompt never
#: serves answers to the old one.
PROMPT_VERSION = "pe-suggest-v1"


class _Suggestion(BaseModel):
    target: str
    note: str = ""


class _Reply(BaseModel):
    suggestions: List[_Suggestion] = Field(default_factory=list)


SYSTEM = prompts.text("pe.system", max_suggestions=MAX_SUGGESTIONS)


def _style_text(style: Optional[dict], locale: str) -> str:
    if not style:
        return ""
    lines = [f"Tone: {style.get('tone', 'neutral')}; register: "
             f"{style.get('register', 'standard')}; audience: "
             f"{style.get('audience', 'general')}."]
    if style.get("do"):
        lines.append("Do: " + "; ".join(style["do"]))
    if style.get("dont"):
        lines.append("Don't: " + "; ".join(style["dont"]))
    note = (style.get("per_locale_notes") or {}).get(locale)
    if note:
        lines.append(f"For {locale}: {note}")
    return "**STYLE:**\n" + "\n".join(lines)


def build_prompt(segment: dict, *, source_lang: str, locale: str,
                 pivot_lang: Optional[str], glossary: Optional[Glossary],
                 style: Optional[dict], neighbours: List[dict],
                 tm: List[dict], qa: List[dict],
                 instruction: str = "",
                 source_notes: Optional[List[str]] = None) -> str:
    """The user message. Pure, so tests can read exactly what is sent."""
    original = pe_qa.source_of(segment)
    parts = [f"Language pair: {source_lang} → {locale}."]
    if segment.get("context"):
        parts.append(f"**CONTEXT:** {segment['context']}")
    if segment.get("keys"):
        parts.append(f"**KEY:** {segment['keys'][0]}")
    if glossary is not None:
        brief = render_brief(glossary.brief_for([original]))
        if brief:
            parts.append(brief)
    style_text = _style_text(style, locale)
    if style_text:
        parts.append(style_text)
    if source_notes:
        # #173: what the client answered about this string's source
        parts.append(prompts.text("shared.client_source_answers") + "\n"
                     + "\n".join(f"- {n}" for n in source_notes))
    if neighbours:
        parts.append("**NEIGHBOURING STRINGS (for consistency):**\n" + "\n".join(
            f'- "{pe_qa.source_of(n)}" → "{n["target"]}"' for n in neighbours))
    if tm:
        def breaks(m: dict) -> str:
            # #168: a match that breaks the glossary is shown, never copied
            terms = m.get("breaks") or {}
            return ("" if not terms else " — BREAKS THE GLOSSARY ("
                    + "; ".join(f'"{t}" must be "{r}"'
                                for t, r in terms.items())
                    + "): do not copy those terms")
        parts.append("**TRANSLATION MEMORY:**\n" + "\n".join(
            f'- {m["score"]}% ({m["origin"]}): "{m["source"]}" → '
            f'"{m["target"]}"{breaks(m)}' for m in tm[:2]))
    parts.append(f"**SOURCE ({source_lang}):**\n{original}")
    if segment.get("original_source") and pivot_lang:
        parts.append(f"**SAME TEXT IN {pivot_lang} (pivot, for reference):**"
                     f"\n{segment['source']}")
    parts.append(f"**MACHINE TRANSLATION:**\n{segment.get('mt_target', '')}")
    parts.append(f"**CURRENT TRANSLATION ({locale}):**\n{segment['target']}")
    if qa:
        parts.append("**QA FINDINGS ON THE CURRENT TRANSLATION:**\n" + "\n".join(
            f"- {f.get('bug_type')} ({f.get('severity')}): {f.get('message')}"
            for f in qa))
    if instruction:
        parts.append(f"**EDITOR'S REQUEST:** {instruction}")
    return "\n\n".join(parts)


def cache_key(provider: Provider, user: str) -> str:
    raw = "\x1f".join((PROMPT_VERSION, provider.name, provider.model,
                       SYSTEM, user))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _segment_tokens(user: str, est) -> int:
    """The longer of the prompt's source and current translation."""
    parts = re.findall(r"\*\*(?:SOURCE \([^)]*\)|CURRENT TRANSLATION "
                       r"\([^)]*\)):\*\*\n(.*?)(?=\n\n\*\*|\Z)", user, re.S)
    return max((est(p) for p in parts), default=0)


def ask(provider: Provider, user: str) -> List[dict]:
    """One completion → up to MAX_SUGGESTIONS distinct, non-empty targets."""
    # Up to MAX_SUGGESTIONS whole translations of the segment: room for
    # each, sized by the prompt's source and current translation (#139).
    from ..agents import MAX_OUTPUT, est_tokens
    reply = complete_json(provider, SYSTEM, user, _Reply, temperature=0.4,
                          max_tokens=min(MAX_OUTPUT, max(
                              1200, 600 + MAX_SUGGESTIONS * (
                                  100 + 2 * _segment_tokens(user, est_tokens)))))
    out, seen = [], set()
    for s in reply.suggestions:
        target = s.target.strip("\n")
        if not target.strip() or target in seen:
            continue
        seen.add(target)
        out.append({"target": target, "note": s.note.strip()})
        if len(out) >= MAX_SUGGESTIONS:
            break
    return out


def checked(suggestions: List[dict], segment: dict, *, kind: str,
            source_lang: str, locale: str,
            glossary: Optional[Glossary]) -> List[dict]:
    """Each suggestion with the Tier-1 QA findings for it. `ok` is False
    when one is HIGH (a broken placeholder, a missed locked term…): it is
    still shown, marked, because the editor may know better."""
    out = []
    for s in suggestions:
        findings = pe_qa.check(segment, s["target"], kind=kind,
                               source_lang=source_lang, locale=locale,
                               glossary=glossary)
        out.append({**s, "qa": findings, "ok": not pe_qa.has_high(findings)})
    return out


def dumps(suggestions: List[dict]) -> str:
    return json.dumps(suggestions, ensure_ascii=False)
