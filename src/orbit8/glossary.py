"""Layered glossary: T1 game (locked at G1) > T2 genre (tenant library) >
T3 standard UI (cross-game library). Precedence is strict — the merged brief
a batch sees is the T1-wins view (LIFECYCLE stage 3).

This module has NO write path to a locked glossary. Post-G1 changes travel
exclusively through an `AuditedFixRequest` artifact that re-opens G1
(design §7: a prompt instruction is a suggestion; a missing tool is a
guarantee).

File format is shared with localization-pipeline `glossaries/`:
    {"metadata": {...}, "terms": {"<term>": {"translation": "...", ...}}}
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .gate_checks import term_in_text
from . import prompts
from .schemas import ForbiddenRendering, GlossaryBrief, TermBrief


#: How a term's capitalization is held (`gate_checks.TERM_CASE_MODES`).
#: `context` (default): the term is case-insensitive and the translator
#: capitalizes it as the style guide says for the sentence. `exact`:
#: "force capitalization" — the rendering must appear exactly as written.
DEFAULT_CASE = "context"
FORCED_CASE = "exact"


def merge_case_variants(terms: Dict[str, dict]
                        ) -> Tuple[Dict[str, dict], List[dict]]:
    """One entry per term, whatever its capitalization (#166).

    A glossary names a WORD: "Rift" and "rift" are the same source term,
    and keeping both under different renderings let whichever came last
    silently replace the other — a preferred "rift" → 裂缝 wiped out the
    locked "Rift" → 裂隙. Variants are merged on purpose instead:

    - the same rendering: one entry (locked if either was), nothing to say;
    - a locked entry against an unlocked one: the locked one stays;
    - two locked (or two unlocked) entries that disagree: the first stays
      and the disagreement is returned, for a person to decide at G1.

    Returns (merged terms, notes: [{term, kept, dropped, reason}])."""
    merged: Dict[str, dict] = {}
    spelled: Dict[str, str] = {}               # lower -> spelling kept
    notes: List[dict] = []
    for term, entry in terms.items():
        key = term.lower()
        if key not in spelled:
            spelled[key] = term
            merged[term] = entry
            continue
        kept_term = spelled[key]
        kept = merged[kept_term]
        same = ((kept.get("translation") or "").strip()
                == (entry.get("translation") or "").strip())
        if same:
            if entry.get("locked") and not kept.get("locked"):
                merged[kept_term] = {**kept, "locked": True}
            continue
        if entry.get("locked") and not kept.get("locked"):
            del merged[kept_term]
            merged[term] = entry
            spelled[key] = term
            notes.append({"term": term, "kept": entry, "dropped": kept,
                          "dropped_term": kept_term,
                          "reason": "locked over preferred"})
        elif kept.get("locked") and not entry.get("locked"):
            notes.append({"term": kept_term, "kept": kept, "dropped": entry,
                          "dropped_term": term,
                          "reason": "locked over preferred"})
        else:
            notes.append({"term": kept_term, "kept": kept, "dropped": entry,
                          "dropped_term": term, "reason": "conflict"})
    return merged, notes


class Glossary:
    def __init__(self, game: str, locale: str, asset_version: int = 1):
        self.game = game
        self.locale = locale
        self.asset_version = asset_version
        self.terms: Dict[str, TermBrief] = {}
        #: renderings the client forbids (#143)
        self.forbidden: List[ForbiddenRendering] = []
        #: case variants merged on load (`merge_case_variants`)
        self.case_notes: List[dict] = []

    # ------------------------------------------------------------ loading

    @classmethod
    def from_layers(cls, game: str, locale: str, *,
                    t1: Optional[dict] = None,
                    t2: Optional[Dict[str, str]] = None,
                    t3: Optional[Dict[str, str]] = None,
                    asset_version: int = 1) -> "Glossary":
        """Merge with strict precedence: lower tiers first, T1 overwrites."""
        glossary = cls(game, locale, asset_version)
        for tier, layer in ((3, t3), (2, t2)):
            for term, translation in (layer or {}).items():
                glossary.terms[term.lower()] = TermBrief(
                    term=term, translation=translation, tier=tier)
        t1_terms, glossary.case_notes = merge_case_variants(
            (t1 or {}).get("terms", {}))
        for term, entry in t1_terms.items():
            glossary.terms[term.lower()] = TermBrief(
                term=term, translation=entry["translation"],
                type=entry.get("type", "other"), tier=1,
                locked=bool(entry.get("locked")),
                forms=dict(entry.get("forms") or {}),
                case=entry.get("case") or DEFAULT_CASE,
                variants=list(entry.get("variants") or []),
                en_anchor=entry.get("en_anchor"),
                sense_note=entry.get("sense_note"),
                distinct_from=entry.get("distinct_from", []),
                examples=entry.get("examples", []),
                dnt=bool(entry.get("dnt")))
        glossary.forbidden = [
            ForbiddenRendering(term=f.get("term") or None, text=f["text"],
                               note=f.get("note") or None)
            for f in (t1 or {}).get("forbidden", []) if f.get("text")]
        return glossary

    @classmethod
    def load_t1_file(cls, path: Path) -> dict:
        return json.loads(Path(path).read_text(encoding="utf-8"))

    # ------------------------------------------------------------ queries

    def locked_map(self, locked_only: bool = False) -> Dict[str, str]:
        """source term -> rendering, for the deterministic gate.
        Only T1 terms are hard gate constraints; T2/T3 steer prompts.

        ``locked_only`` restricts the map to entries a human actually
        ratified.

        The two callers differ ON PURPOSE, and the difference is easy to
        misread as a bug:

        - the **T1 term check** (controller, external_lqa) passes NOTHING,
          so every tier-1 term is enforced. A tier-1 entry got there by a
          deliberate act — a publisher's glossary, an operator's ruling —
          and is authoritative on arrival.
        - the **T2 consistency check** (graphs/lqa.py) passes
          ``locked_only=True``. It flags a term rendered inconsistently
          ACROSS the corpus, which is a much stronger claim, so it speaks
          only for renderings a human ratified.

        So ``locked`` is provenance — "a human signed off on this" — not a
        switch that turns enforcement on. An unlocked termbase still
        produces T1 terminology findings.
        """
        return {t.term: t.translation for t in self.terms.values()
                if t.tier == 1 and (t.locked or not locked_only)}

    def gate_terms(self) -> dict:
        """The GateConfig fields this glossary decides: locked renderings,
        declared forms, capitalization and approved variants, do-not-
        translate literals, forbidden renderings (#143).

        Every check that takes a glossary builds its GateConfig from THIS
        (#168), so the translator's prompt, the gate, LQA, TM reuse and the
        post-editing QA all hold a term to the same rule: a form the prompt
        says satisfies a term satisfies it everywhere, and a forced
        capitalization is enforced everywhere."""
        enforced = [t for t in self.terms.values() if t.tier == 1]
        return {"locked_terms": self.locked_map(),
                "preferred": [t.term for t in enforced if not t.locked],
                "term_forms": {t.term: dict(t.forms) for t in enforced
                               if t.forms},
                "term_case": {t.term: t.case for t in enforced
                              if t.case != DEFAULT_CASE},
                "term_variants": {t.term: list(t.variants) for t in enforced
                                  if t.variants},
                "dnt": [t.term for t in enforced if t.dnt],
                "forbidden": [(f.term, f.text) for f in self.forbidden]}

    def prefill(self, source: str) -> Optional[str]:
        """Whole-string exact term hit ⇒ translation with zero LLM cost."""
        entry = self.terms.get(source.strip().lower())
        return entry.translation if entry else None

    def brief_for(self, texts: List[str]) -> GlossaryBrief:
        """Per-batch slice: only the terms a batch is actually subject to.

        Nested entries are resolved by longest match, the same rule the
        deterministic gate applies (`gate_checks.applicable_terms`), so
        the prompt and the gate cannot disagree about which term governs
        a span. Sorting alone was not enough: a sentence containing
        "Autumn Spirit Guardian" used to show the model SIX renderings —
        'Autumn Spirit Guardian', 'Spirit Guardian', 'Guardian' and
        'spirit' among them — four of which do not apply, inviting the
        translator to use 灵体 inside 秋之守护灵 and the reviewer to file a
        terminology defect when it is absent.

        A shorter term still appears when it occurs somewhere the longer
        one does not cover, because there it genuinely applies.
        """
        from .gate_checks import applicable_terms
        renderings = {t.term: t.translation for t in self.terms.values()}
        governing: set = set()
        for text in texts:
            governing |= set(applicable_terms(text, renderings))
        matched = [entry for entry in sorted(self.terms.values(),
                                             key=lambda t: len(t.term),
                                             reverse=True)
                   if entry.term in governing]
        banned = [f for f in self.forbidden
                  if f.term is None
                  or any(term_in_text(f.term, t) for t in texts)]
        return GlossaryBrief(game=self.game, locale=self.locale,
                             asset_version=self.asset_version, terms=matched,
                             forbidden=banned)


def render_brief(brief: GlossaryBrief) -> str:
    """The glossary section of a Translator/Critic prompt.

    LOCKED and unlocked terms are rendered as separate blocks with
    different authority. A termbase is mostly mined guesses; labelling
    them all "locked" invites the reviewer to file a HIGH terminology
    defect against a preference no human ever ratified.
    """
    if not brief.terms and not brief.forbidden:
        return ""
    locked = [t for t in brief.terms if t.locked]
    preferred = [t for t in brief.terms if not t.locked]

    def render(t: TermBrief) -> str:
        line = f'  • "{t.term}" → "{t.translation}"'
        if t.dnt:
            line = f'  • "{t.term}" — DO NOT TRANSLATE: keep it exactly as written'
        if t.forms:
            shown = ", ".join(f"{pos}: {form}"
                              for pos, form in sorted(t.forms.items()))
            line += f" (forms — {shown})"
        if t.variants:
            line += f" (also accepted: {', '.join(t.variants)})"
        if t.case == FORCED_CASE and not t.dnt:
            line += " [EXACT CAPITALIZATION — write it exactly as shown]"
        if t.tier > 1:
            line += f" [T{t.tier}]"
        if t.en_anchor:
            line += f" (en: {t.en_anchor})"
        if t.sense_note:
            line += f" — sense: {t.sense_note}"
        if t.distinct_from:
            line += f" — distinct from: {', '.join(t.distinct_from)}"
        return line

    lines: List[str] = []
    if locked:
        lines.append(prompts.text("glossary.locked_header"))
        lines += [render(t) for t in locked]
    if preferred:
        if lines:
            lines.append("")
        lines.append(prompts.text("glossary.preferred_header"))
        lines += [render(t) for t in preferred]
    if brief.forbidden:
        if lines:
            lines.append("")
        lines.append(prompts.text("glossary.forbidden_header"))
        for f in brief.forbidden:
            where = f' for "{f.term}"' if f.term else " anywhere"
            lines.append(f'  • "{f.text}"{where}'
                         + (f" — {f.note}" if f.note else ""))
    lines += ["", prompts.text("glossary.notes")]
    return "\n".join(lines)
