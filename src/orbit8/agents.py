"""The LLM agents — stateless prompt functions, one call each.

Every function returns ``(payload, model_fingerprint)`` so the Controller
can stamp attribution into the artifact envelope, and the Translator takes
a domain label for domain-aware prompt emphasis (S2 → S4).

The prompt wording is not part of this repository: each instruction is
looked up by id in the prompt pack (`prompts.py`, docs/PROMPTS.md).

Boundary rules (design §4, §7):
- The Critic reports findings; it NEVER decides whether to loop.
- Agents return typed objects; they never write artifacts or touch disk.
- The Critic never sees the Translator's reasoning (isolation rule).
"""
from __future__ import annotations

import json
import logging
import re
from typing import Dict, Iterable, List, Optional, Tuple

from . import prompts
from .glossary import render_brief
from .llm import Provider, complete_json, model_fingerprint
from .schemas import (BatchTranslation, Domain, DomainLabels, Finding,
                      GlossaryBrief, IntakeBrief, MarketingKit,
                      MarketReport, Review, StyleBrief, TERM_TYPES,
                      TermJudgements, TestCaseBatch, TestPlan, Verdict)

_log = logging.getLogger(__name__)

PRESERVE_RULES = prompts.text("shared.preserve_rules")

# Domain-aware prompt emphasis (LIFECYCLE stage 2: labels change behavior).
DOMAIN_EMPHASIS = {
    domain: prompts.text(f"translator.domain.{domain.value}")
    for domain in (Domain.UI, Domain.DIALOGUE, Domain.MAP, Domain.ITEM_DESC,
                   Domain.SYSTEM, Domain.MARKETING)}

_ITEM_SEP = "### "


# --------------------------------------------------------- output budgets
#
# A structured answer cut off at max_tokens fails validation, and the
# repair attempt tends to drop fields to fit (#139: a test plan lost every
# case's steps). Each budget below grows with what the answer must hold
# (how long the strings are, how many languages or platforms) and is never
# below the fixed one it replaced. A general retry-with-more-room belongs
# to the self-diagnosis work (#111); these are the per-call sizes.

#: The most output any call asks for (the repair path's cap in llm.py).
MAX_OUTPUT = 16000
_CJK = re.compile("[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff"
                  "\uac00-\ud7a3\uf900-\ufaff]")


def est_tokens(text: Optional[str]) -> int:
    """Rough, generous token count: one per CJK character, one per three
    other characters."""
    text = text or ""
    cjk = len(_CJK.findall(text))
    return cjk + (len(text) - cjk) // 3 + 1


def _budget(floor: int, need: int) -> int:
    return min(MAX_OUTPUT, max(floor, need))


def translation_budget(texts: Iterable[str], *, extra: int = 500,
                       per_item: int = 80) -> int:
    """Room for a translation of each text: twice its tokens (zh→en and
    en→de grow) plus the key, JSON and term decisions."""
    texts = list(texts)
    return _budget(200 * len(texts) + extra,
                   extra + sum(per_item + 2 * est_tokens(t) for t in texts))


def _render_batch(items: List[Tuple[str, str]]) -> str:
    # "### END" terminates the block list so item boundaries are unambiguous
    # (both for models and for the dry-run EchoProvider's parser).
    return ("\n".join(f"{_ITEM_SEP}{key}\n{text}" for key, text in items)
            + f"\n{_ITEM_SEP}END")


def _revisions_section(
        revisions: Dict[str, Tuple[Optional[str], str]]) -> str:
    """Strings whose source changed in a new version (#125): the client
    edited the text, and the old translation was approved. A minimal edit
    keeps what was approved (wording, terms, length) wherever it still
    holds; a fresh translation would throw that away for no reason."""
    lines = []
    for key, (old_text, old_target) in revisions.items():
        was = f'was "{old_text}", ' if old_text else ""
        lines.append(f'- {key}: the source {was}translated "{old_target}"')
    return prompts.text("translator.revisions") + "\n" + "\n".join(lines)


def source_notes_section(notes: Dict[str, List[str]]) -> str:
    """What the client answered about these strings' source (#173): an
    agreed correction is what to translate; an answer settles a meaning,
    a name or a value the source got wrong or left open."""
    lines = [f"- {key}: {note}" for key, items in notes.items()
             for note in items]
    return (prompts.text("shared.client_source_answers") + "\n"
            + "\n".join(lines))


def _json_shape(keys: List[str]) -> str:
    return (
        "Respond with ONLY this JSON object (no prose, no code fences):\n"
        '{"items": [{"key": "<key>", "target_text": "<translation>", '
        '"term_decisions": {"<source term>": "<rendering you used>"}, '
        '"notes": null}]}\n'
        f"items MUST contain exactly these keys, once each: {', '.join(keys)}")


def _style_section(brief: Optional[StyleBrief], locale: str) -> str:
    if brief is None:
        return ""
    lines = [f"**STYLE:** genre {'/'.join(brief.genre) or 'unknown'}; "
             f"tone {brief.tone}; register {brief.register}; "
             f"audience {brief.audience}."]
    for rule in brief.do:
        lines.append(f"- do: {rule}")
    for rule in brief.dont:
        lines.append(f"- don't: {rule}")
    note = brief.per_locale_notes.get(locale, "")
    if note:
        lines.append(f"- {locale}: {note}")
    return "\n".join(lines)


class CoverageError(RuntimeError):
    """The model left strings out of a batch, even after being asked again
    for just those (#18)."""


def _covered(result: BatchTranslation,
             expected: List[str]) -> Tuple[BatchTranslation, List[str]]:
    """Keep the items the batch asked for, once each, and say which are
    missing. A key nobody asked for (the model running on to a next
    string, #18) or a second copy of one is dropped rather than failing
    the whole batch: it was never going to be used."""
    want, seen, kept = set(expected), set(), []
    for item in result.items:
        if item.key in want and item.key not in seen:
            seen.add(item.key)
            kept.append(item)
    dropped = len(result.items) - len(kept)
    if dropped:
        _log.warning("batch: dropped %d item(s) the batch did not ask for "
                     "or repeated", dropped)
    return (result.model_copy(update={"items": kept}),
            [k for k in expected if k not in seen])


# -------------------------------------------------------------- translator

def translate_batch(provider: Provider, items: List[Tuple[str, str]], *,
                    source_lang: str, target_lang: str, game: str,
                    domain: Optional[Domain] = None,
                    glossary_brief: Optional[GlossaryBrief] = None,
                    style_brief: Optional[StyleBrief] = None,
                    tm_examples: Optional[List[Tuple[str, str]]] = None,
                    temperature: float = 0.3,
                    style_guide=None,
                    conversation: bool = False,
                    revisions: Optional[Dict[str, Tuple[Optional[str], str]]]
                    = None,
                    source_notes: Optional[Dict[str, List[str]]] = None,
                    _retry: bool = False,
                    ) -> Tuple[BatchTranslation, str]:
    """The Translator — domain-aware (design LIFECYCLE S2→S4).
    ``style_guide`` supplies the per-language-pair rules for this
    ``domain`` (STANDARDS §2.2). ``revisions``: key → (old source, old
    translation) for strings whose text changed in a new version of the
    sources (#125); each is revised from its old translation."""
    system = prompts.text("translator.system", game=game,
                          source_lang=source_lang, target_lang=target_lang)
    sections = [_style_section(style_brief, target_lang)]
    if style_guide is not None:
        sections.append(style_guide.render_prompt(
            domain.value if hasattr(domain, "value") else domain))
    if domain:
        sections.append(f"**DOMAIN:** {DOMAIN_EMPHASIS[domain]}")
    if glossary_brief:
        sections.append(render_brief(glossary_brief))
    if tm_examples:
        sections.append(
            prompts.text("translator.tm_examples") + "\n"
            + "\n".join(f'- "{s}" → "{t}"' for s, t in tm_examples[:5]))
    lead = prompts.text("translator.lead", target_lang=target_lang)
    if conversation:
        # The batch IS an exchange, in order. Saying so is what turns a
        # list of independent strings into context the model can use for
        # pronouns, honorifics, and callbacks to an earlier line — the
        # whole reason story batches are built by conversation.
        lead = prompts.text("translator.lead_conversation",
                            target_lang=target_lang)
    if revisions:
        sections.append(_revisions_section(revisions))
    if source_notes:
        sections.append(source_notes_section(source_notes))
    sections += [PRESERVE_RULES, lead,
                 _render_batch(items),
                 _json_shape([k for k, _ in items])]
    user = "\n\n".join(s for s in sections if s)
    result = complete_json(provider, system, user, BatchTranslation,
                           temperature=temperature,
                           max_tokens=translation_budget(
                               t for _, t in items))
    result, missing = _covered(result, [k for k, _ in items])
    if _retry:
        return result, model_fingerprint(provider, system)   # caller checks
    if missing:
        # Ask again for just the strings it left out, once.
        again, _ = translate_batch(
            provider, [(k, t) for k, t in items if k in set(missing)],
            source_lang=source_lang, target_lang=target_lang, game=game,
            domain=domain, glossary_brief=glossary_brief,
            style_brief=style_brief, tm_examples=tm_examples,
            temperature=temperature, style_guide=style_guide,
            conversation=False,
            revisions={k: v for k, v in (revisions or {}).items()
                       if k in set(missing)} or None,
            source_notes={k: v for k, v in (source_notes or {}).items()
                          if k in set(missing)} or None,
            _retry=True)
        result = result.model_copy(update={"items": result.items + again.items})
        got = {i.key for i in result.items}
        missing = [k for k in missing if k not in got]
    if missing:
        raise CoverageError(
            f"the model left {len(missing)} of {len(items)} strings out of "
            f"its answer, twice ({', '.join(missing[:10])}"
            f"{'…' if len(missing) > 10 else ''}); resume the job to try "
            f"again")
    return result, model_fingerprint(provider, system)


# ------------------------------------------------------------------ repair

def repair_batch(provider: Provider,
                 flagged: List[Tuple[str, str, str, List[Finding]]], *,
                 source_lang: str, target_lang: str, game: str,
                 glossary_brief: Optional[GlossaryBrief] = None,
                 style_brief: Optional[StyleBrief] = None,
                 style_guide=None,
                 domain: Optional[str] = None
                 ) -> Tuple[BatchTranslation, str]:
    """The Repair agent — flagged: [(key, source, previous, findings)].
    Consumes findings, produces a new candidate. The route node — never this
    agent — decides whether the loop continues.

    This agent also writes the SUGGESTED TRANSLATION shipped in client bug
    reports and PE forms, so its output must satisfy the same glossary and
    style standard as a delivery: a suggestion that violates the rules is
    a defect we authored ourselves.
    """
    system = prompts.text("repair.system", game=game,
                          source_lang=source_lang, target_lang=target_lang)
    blocks = []
    for key, source, previous, findings in flagged:
        lines = [f"{_ITEM_SEP}{key}", f"source: {source}",
                 f"previous: {previous}", "findings:"]
        for f in findings:
            lines.append(
                f"- [{f.bug_type.value}/{f.severity.value}] {f.message}"
                + (f" | evidence: {f.evidence}" if f.evidence else "")
                + (f" | suggested_fix: {f.suggested_fix}" if f.suggested_fix else ""))
        blocks.append("\n".join(lines))
    sections = []
    if glossary_brief:
        sections.append(render_brief(glossary_brief))
    sections.append(_style_section(style_brief, target_lang))
    if style_guide is not None:
        # the repair output IS a deliverable: it must obey the same
        # rules the reviewer judges by (STANDARDS §2.2)
        sections.append(style_guide.render_prompt(domain))
    sections += [PRESERVE_RULES,
                 "Fix each item:", "\n\n".join(blocks),
                 _json_shape([key for key, *_ in flagged])]
    user = "\n\n".join(s for s in sections if s)
    result = complete_json(provider, system, user, BatchTranslation,
                           temperature=0.1,
                           max_tokens=translation_budget(
                               previous or source
                               for _, source, previous, _ in flagged))
    # A string left out keeps its previous translation: every caller
    # treats a repair as a candidate, never as required.
    result, _missing = _covered(result, [key for key, *_ in flagged])
    return result, model_fingerprint(provider, system)


# ------------------------------------------------------------------ critic

CRITIC_TAXONOMY = prompts.text("critic.taxonomy")


def _client_lang_directive(client_lang: Optional[str]) -> str:
    if not client_lang:
        return ""
    return prompts.text("shared.report_language", client_lang=client_lang)


def review_batch(provider: Provider, items: List[Tuple[str, str, str]], *,
                 source_lang: str, target_lang: str, game: str,
                 known_findings: Optional[List[Finding]] = None,
                 glossary_brief: Optional[GlossaryBrief] = None,
                 style_brief: Optional[StyleBrief] = None,
                 client_lang: Optional[str] = None,
                 style_guide=None,
                 domain: Optional[str] = None) -> Tuple[Review, str]:
    """The Critic — items: [(key, source, target)]. Sees only
    source/target/constraints, never the Translator's reasoning. Produces
    findings and severities; does NOT decide whether to loop.
    ``style_guide`` supplies the rubric rules for this language pair and
    ``domain``; findings must cite the rule id."""
    system = prompts.text("critic.system", source_lang=source_lang,
                          target_lang=target_lang)
    sections = [f"**BUG TAXONOMY:** {CRITIC_TAXONOMY}",
                _client_lang_directive(client_lang)]
    if glossary_brief:
        sections.append(render_brief(glossary_brief))
    sections.append(_style_section(style_brief, target_lang))
    if style_guide is not None:
        # render_prompt owns the format + citation instruction
        # (STANDARDS §2.2); here we only say what BUG TYPE to file.
        rubric = style_guide.render_prompt(domain)
        if rubric:
            sections.append(
                rubric + "\n" + prompts.text("critic.style_violation"))
    if known_findings:
        sections.append(
            "**ALREADY KNOWN (do not re-report):**\n" + "\n".join(
                f"- {f.key}: [{f.bug_type.value}] {f.message}"
                for f in known_findings))
    sections.append("Review each item:\n" + "\n".join(
        f"{_ITEM_SEP}{key}\nsource: {src}\ntarget: {tgt}"
        for key, src, tgt in items))
    sections.append(
        "Respond with ONLY this JSON object:\n"
        '{"findings": [{"key": "...", "bug_type": "<taxonomy>", '
        '"severity": "high|medium|low", "message": "...", '
        '"evidence": "<exact offending span>", "suggested_fix": null}]}\n'
        'If everything is correct: {"findings": []}')
    user = "\n\n".join(s for s in sections if s)
    # Worst case every item is flagged with an evidence span and a fix, so
    # the budget must cover a finding per item, not an average — a
    # truncated completion is an unparseable one.
    result = complete_json(provider, system, user, Review,
                           temperature=0.0,
                           max_tokens=_budget(
                               300 * len(items) + 800,
                               800 + sum(300 + 2 * est_tokens(tgt)
                                         for _, _, tgt in items)))
    return result, model_fingerprint(provider, system)


# ---------------------------------------------------------------- verifier

def verify_finding(provider: Provider, *, key: str, source: str, target: str,
                   finding: Finding, source_lang: str, target_lang: str,
                   game: str,
                   glossary_brief: Optional[GlossaryBrief] = None,
                   style_brief: Optional[StyleBrief] = None,
                   client_lang: Optional[str] = None) -> Tuple[Verdict, str]:
    """The Verifier — second-layer review of one flag. Returns
    confirm / overturn / uncertain; never introduces new bug categories."""
    system = prompts.text("verifier.system", source_lang=source_lang,
                          target_lang=target_lang)
    sections = [_client_lang_directive(client_lang)]
    if glossary_brief:
        sections.append(render_brief(glossary_brief))
    sections.append(_style_section(style_brief, target_lang))
    sections.append(
        "## First-pass flag\n"
        f"- bug_type: {finding.bug_type.value}\n"
        f"- severity: {finding.severity.value}\n"
        f"- message: {finding.message}\n"
        f"- evidence: {finding.evidence or '(none)'}")
    sections.append(
        "## Pair under review\n"
        f"- key: {key}\n"
        f"- source ({source_lang}): {source}\n"
        f"- target ({target_lang}): {target}")
    sections.append(
        "Respond with ONLY this JSON object:\n"
        '{"decision": "confirm|overturn|uncertain", "confidence": 0.0, '
        '"reasoning": "<= 3 short sentences", "suggested_target": null}')
    user = "\n\n".join(s for s in sections if s)
    # suggested_target can be the whole corrected translation
    result = complete_json(provider, system, user, Verdict,
                           temperature=0.0,
                           max_tokens=_budget(600, 400 + 2 * est_tokens(target)))
    return result, model_fingerprint(provider, system)


# --------------------------------------------------------- context analyst

def analyze_style(provider: Provider, samples: List[str], *, game: str,
                  source_lang: str, target_locales: List[str],
                  client_notes: Optional[str] = None) -> Tuple[StyleBrief, str]:
    """The Context Analyst — one call per job (Stage 2)."""
    system = prompts.text("context_analyst.system")
    sections = [f"Game: {game} ({source_lang} source). "
                f"Target locales: {', '.join(target_locales)}."]
    if client_notes:
        sections.append(f"**CLIENT STYLE GUIDE:**\n{client_notes}")
    sections.append("**SAMPLE STRINGS (short → long):**\n"
                    + "\n".join(f"- {s}" for s in samples))
    sections.append(
        "Respond with ONLY this JSON object:\n"
        '{"genre": ["..."], "tone": "...", "register": "...", '
        '"audience": "...", "do": ["..."], "dont": ["..."], '
        '"per_locale_notes": {"<locale>": "..."}, '
        f'"confidence": "high|medium|low", "sample_size": {len(samples)}}}\n'
        f"per_locale_notes MUST contain a key for each of: "
        f"{', '.join(target_locales)}")
    # one note per locale: a job with many languages needs room for each
    brief = complete_json(provider, system, "\n\n".join(sections), StyleBrief,
                          temperature=0.2,
                          max_tokens=_budget(1500,
                                             1000 + 200 * len(target_locales)))
    for locale in target_locales:            # contract: never missing keys
        brief.per_locale_notes.setdefault(locale, "")
    return brief, model_fingerprint(provider, system)


# ------------------------------------------------------- domain classifier

DOMAIN_GUIDE = prompts.text("classifier.domain_guide")


CLASSIFY_SYSTEM = prompts.text("classifier.system")


def classify_domains(provider: Provider, items: List[tuple]
                     ) -> Tuple[DomainLabels, str]:
    """The Domain Classifier — LLM upgrade over the rules-based
    v0 in context.py (design §8). Items are (key, text) or (key, text,
    location); a location (the `#:` reference, an engine path) is shown
    as a `file:` line, since it often says what the string is."""
    system = CLASSIFY_SYSTEM
    shown = [(item[0], f"file: {item[2]}\n{item[1]}"
              if len(item) > 2 and item[2] else item[1]) for item in items]
    items = [(item[0], item[1]) for item in items]
    user = "\n\n".join([
        f"**DOMAINS:** {DOMAIN_GUIDE}",
        "Classify each item:",
        _render_batch(shown),
        "Respond with ONLY this JSON object:\n"
        '{"items": [{"key": "<key>", "domain": "<domain>", '
        '"confidence": 1.0}]}\n'
        f"items MUST contain exactly these keys, once each: "
        f"{', '.join(k for k, _ in items)}"])
    # every label repeats its key, and game keys can be long
    labels = complete_json(provider, system, user, DomainLabels,
                           temperature=0.0,
                           max_tokens=_budget(
                               40 * len(items) + 200,
                               200 + sum(30 + est_tokens(k)
                                         for k, _ in items)))
    got = sorted(i.key for i in labels.items)
    if got != sorted(k for k, _ in items):
        raise RuntimeError(f"domain coverage violation: expected "
                           f"{[k for k, _ in items]}, got {got}")
    return labels, model_fingerprint(provider, system)


# ------------------------------------------------------------ terminologist

def judge_terms(provider: Provider, candidates: List[dict], *, game: str,
                source_lang: str, target_locales: List[str],
                decided: Optional[Dict[str, Dict[str, str]]] = None,
                genre: str = "") -> Tuple[TermJudgements, str]:
    """The Terminologist judges terms the
    code mined from the whole corpus (#143). It never invents one, so
    every term it keeps occurs in the source as written.

    `candidates`: {"i", "term", "freq", "alone", "in", "examples"}.
    `decided`: client or locked terms that occur inside these candidates,
    term → {locale: rendering}; they are settled, and a candidate that
    contains one uses its rendering. Output is STAGED; nothing enters the
    locked glossary without gate G1."""
    system = prompts.text("terminologist.system", game=game, genre=genre)
    sections = [f"Source language: {source_lang}. Target languages: "
                + ", ".join(target_locales) + "."]
    if decided:
        sections.append(
            prompts.text("terminologist.decided_terms") + "\n" + "\n".join(
                f"- {term} → " + "; ".join(f"{loc}: {r}"
                                           for loc, r in renders.items())
                for term, renders in sorted(decided.items())))
    sections.append("**CANDIDATES:**\n" + "\n".join(
        json.dumps(c, ensure_ascii=False) for c in candidates))
    sections.append(
        "Answer every candidate, by its `i`. Respond with ONLY this JSON "
        "object:\n"
        '{"terms": [{"i": 0, "keep": true, "type": "'
        + "|".join(TERM_TYPES) + '", "proposed": {'
        + ", ".join(f'"{loc}": "..."' for loc in target_locales)
        + '}, "note": null}, {"i": 1, "keep": false}]}\n'
        "`proposed` has every target language for a kept term.")
    # a kept term carries a rendering per locale, about as long as it
    budget = _budget(800, 800 + sum(
        40 + len(target_locales) * (20 + 2 * est_tokens(c["term"]))
        for c in candidates))
    result = complete_json(provider, system, "\n\n".join(sections),
                           TermJudgements, temperature=0.0,
                           max_tokens=budget)
    return result, model_fingerprint(provider, system)


# ----------------------------------------------------------- market analyst

def analyze_market(provider: Provider,
                   intake: IntakeBrief) -> Tuple[MarketReport, str]:
    """The Market Analyst — advisory locale assessment at intake."""
    system = prompts.text("market_analyst.system")
    user = "\n\n".join([
        f"Game: {intake.game} · genre: {', '.join(intake.genre) or 'unknown'} "
        f"· engine: {intake.engine} · platforms: "
        f"{', '.join(intake.platforms) or 'unknown'}",
        f"Reference titles: {', '.join(intake.reference_titles) or 'none given'}",
        f"Candidate locales: {', '.join(intake.target_locales)}",
        "Respond with ONLY this JSON object:\n"
        '{"assessments": [{"locale": "...", "demand": "strong|moderate|'
        'weak|unknown", "comparable_titles": ["..."], '
        '"recommendation": "...", "notes": null}], "summary": "..."}'])
    report = complete_json(provider, system, user, MarketReport,
                           temperature=0.2,
                           max_tokens=_budget(
                               2500, 800 + 350 * len(intake.target_locales)))
    return report, model_fingerprint(provider, system)


# ----------------------------------------------------- test-case generator

#: Focused cases per tester hour.
CASES_PER_HOUR = 10
#: Cases asked for in one call. The whole plan in one answer (~80 cases
#: for the default 8 hours) ran past the output limit, and the repair
#: then dropped `steps` and `expected` to fit (#139).
CASES_PER_CALL = 12
#: Output allowance per case: id, title, 3-5 steps, expected, keys.
TOKENS_PER_CASE = 260


def plan_case_counts(domain_counts: Dict[str, int],
                     tester_hours: float) -> Dict[str, int]:
    """How many cases each domain gets: the hours' worth, shared by string
    volume. Every domain with strings gets at least one, and no domain
    gets more cases than it has strings."""
    volume = {d: n for d, n in domain_counts.items() if n > 0}
    if not volume:
        return {}
    strings = sum(volume.values())
    total = max(len(volume), round(tester_hours * CASES_PER_HOUR))
    total = min(total, strings)
    counts = {d: min(n, max(1, round(total * n / strings)))
              for d, n in volume.items()}
    # Rounding can overshoot; take the surplus from the largest shares.
    while sum(counts.values()) > total:
        d = max(counts, key=lambda k: (counts[k], k))
        if counts[d] <= 1:
            break
        counts[d] -= 1
    return counts


def _test_case_calls(counts: Dict[str, int]) -> List[Tuple[str, int, int, int]]:
    """(domain, cases, part, parts) per call: a domain's cases in even
    chunks of at most CASES_PER_CALL, so every answer fits."""
    calls = []
    for domain, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        parts = -(-n // CASES_PER_CALL)
        size, extra = divmod(n, parts)
        calls += [(domain, size + (1 if i < extra else 0), i + 1, parts)
                  for i in range(parts)]
    return calls


def generate_test_cases(provider: Provider, *, game: str, target_lang: str,
                        domain_counts: Dict[str, int], tester_hours: float,
                        samples: List[Tuple[str, ...]],
                        style_brief: Optional[StyleBrief] = None
                        ) -> Tuple[TestPlan, str]:
    """The Test-Case Generator — samples: (key, source, target)
    or (key, source, target, domain).

    One call per domain chunk of at most CASES_PER_CALL cases (#139), each
    shown that domain's sample strings; the cases are numbered TC-001…
    across the whole plan afterwards."""
    system = prompts.text("test_cases.system")
    counts = plan_case_counts(domain_counts, tester_hours)
    cases: List = []
    notes: List[str] = []
    for domain, n, part, parts in _test_case_calls(counts):
        mine = [s for s in samples if len(s) < 4 or s[3] == domain]
        sections = [
            f"Game: {game}, target language: {target_lang}, "
            f"tester hours for the whole plan: {tester_hours}.",
            "**STRING VOLUME PER DOMAIN:** " + ", ".join(
                f"{d}: {c}" for d, c in domain_counts.items()),
            _style_section(style_brief, target_lang),
            (f"**SAMPLE TRANSLATED STRINGS ({domain}):**\n" + "\n".join(
                f"- [{s[0]}] {s[1]} → {s[2]}" for s in mine[:20]))
            if mine else "",
            f"Write EXACTLY {n} test case(s), all for the `{domain}` domain"
            + (f" (part {part} of {parts} for this domain: cover different "
               "screens and checks than the other parts would)"
               if parts > 1 else "") + ".",
            "Respond with ONLY this JSON object:\n"
            '{"cases": [{"id": "TC-001", "domain": "' + domain + '", '
            '"title": "...", "steps": ["..."], "expected": "...", '
            '"keys": ["..."]}], '
            '"coverage_note": "what these cases do NOT cover"}',
            # Without this the model writes the check type ("UI
            # overflow") in `domain` (#22).
            prompts.text("test_cases.domain_rule", domain=domain)]
        batch = complete_json(
            provider, system, "\n\n".join(s for s in sections if s),
            TestCaseBatch, temperature=0.2,
            max_tokens=1000 + n * TOKENS_PER_CASE)
        cases += batch.cases
        note = batch.coverage_note.strip()
        if note and part == 1:
            notes.append(f"{domain}: {note}")
    for i, case in enumerate(cases, 1):
        case.id = f"TC-{i:03d}"
    plan = TestPlan(game=game, target_lang=target_lang,
                    tester_hours=tester_hours, cases=cases,
                    coverage_note=" ".join(notes) if counts
                    else "No translated strings to test.")
    return plan, model_fingerprint(provider, system)


# --------------------------------------------------------- marketing writer

# (short, long) description character limits per store platform.
PLATFORM_LIMITS = {"steam": (300, 8000), "googleplay": (80, 4000),
                   "epic": (250, 4000)}
DEFAULT_LIMITS = (300, 4000)
#: A character of each CJK language, to size output for its locale.
_LOCALE_SAMPLE = {"zh": "中", "ja": "日", "ko": "한"}


def write_marketing(provider: Provider, *, intake: IntakeBrief,
                    target_locale: str,
                    sample_strings: Optional[List[str]] = None,
                    style_brief: Optional[StyleBrief] = None,
                    market_summary: Optional[str] = None
                    ) -> Tuple[MarketingKit, str]:
    """The Marketing Writer — studio-voice materials only. Never
    fabricated player reviews or comments presented as organic (platforms
    ban astroturfing)."""
    platforms = intake.platforms or ["steam"]
    limits = {p: PLATFORM_LIMITS.get(p.lower(), DEFAULT_LIMITS)
              for p in platforms}
    system = prompts.text("marketing_writer.system",
                          target_locale=target_locale)
    sections = [
        f"Game: {intake.game} · genre: {', '.join(intake.genre) or 'unknown'} "
        f"· target market locale: {target_locale}",
        "Platforms and (short, long) description char limits: " + "; ".join(
            f"{p}: {s}/{l}" for p, (s, l) in limits.items()),
        _style_section(style_brief, target_locale)]
    if market_summary:
        sections.append(f"**MARKET ANALYSIS:** {market_summary}")
    if sample_strings:
        sections.append("**GAME CONTENT SAMPLE (localized):**\n"
                        + "\n".join(f"- {s}" for s in sample_strings[:30]))
    sections.append(
        "Respond with ONLY this JSON object:\n"
        '{"game": "' + intake.game + '", "target_locale": "' + target_locale
        + '", "key_messages": ["..."], '
        '"store_copy": [{"platform": "<platform>", '
        '"short_description": "...", "long_description": "...", '
        '"char_limit_short": 0, "char_limit_long": 0, '
        '"within_limits": true}], '
        '"social_posts": ["..."], "press_blurb": "..."}')
    # Room for every platform's descriptions at their character limits
    # (a CJK character is about a token), plus posts and the blurb.
    per_char = 1.0 if _CJK.search(_LOCALE_SAMPLE.get(
        target_locale.split("-")[0].lower(), "")) else 0.4
    kit = complete_json(provider, system,
                        "\n\n".join(s for s in sections if s),
                        MarketingKit, temperature=0.4,
                        max_tokens=_budget(6000, 2000 + int(per_char * sum(
                            s + long_ for s, long_ in limits.values()))))
    for copy in kit.store_copy:      # limits verified in code, never trusted
        short, long_ = PLATFORM_LIMITS.get(copy.platform.lower(),
                                           DEFAULT_LIMITS)
        copy.char_limit_short, copy.char_limit_long = short, long_
        copy.within_limits = (len(copy.short_description) <= short
                              and len(copy.long_description) <= long_)
    return kit, model_fingerprint(provider, system)
