"""Glossary reference and deterministic QA for the post-editing editor
(stage 3 — docs/POST_EDITING.md).

Nothing here is new judgment: the terms a segment is subject to come from
`Glossary.brief_for` (longest match, the rule the pipeline's prompts use)
and the checks are `gate_checks.run_gate` — the same Tier-1 gate LQA runs.
An editor and LQA can therefore never disagree about a placeholder or a
locked term.

Glossary terms are in the job's ORIGINAL source language, so a pivot
session is matched and checked against `original_source`, not the pivot
text the editor reads.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..gate_checks import (GateConfig, glossary_breaches, locked_in_target,
                           run_gate)
from ..glossary import Glossary
from .source import _latest_glossary

# (path, mtime) -> Glossary: the glossary is re-read only when it changes.
_cache: Dict[Tuple[str, float], Glossary] = {}


def load_glossary(job_dir: Path, locale: str, game: str
                  ) -> Tuple[Optional[Glossary], str]:
    """The job's glossary for `locale` (newest frozen version, else staged),
    and which one it is. (None, "") when the job has none yet."""
    s3 = Path(job_dir) / "s3"
    terms, which = _latest_glossary(s3, locale)
    if not terms:
        return None, ""
    path = (s3 / f"glossary.{which}.{locale}.json" if which != "staged"
            else s3 / f"t1.{locale}.staged.json")
    key = (str(path), path.stat().st_mtime if path.exists() else 0.0)
    if key not in _cache:
        if len(_cache) > 64:
            _cache.clear()
        forbidden: List[dict] = []
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            forbidden = data.get("payload", data).get("forbidden", [])
        _cache[key] = Glossary.from_layers(
            game, locale, t1={"terms": terms, "forbidden": forbidden})
    return _cache[key], which


def source_of(segment: dict) -> str:
    return segment.get("original_source") or segment["source"]


def gate_config(glossary: Optional[Glossary], *, source_lang: str,
                locale: str, terms: bool = True) -> GateConfig:
    """The gate the job's pipeline uses, for the editor (#168): the same
    glossary view (forms, variants, capitalization, lock level, forbidden)
    and the same style guide, so the editor, the gate and LQA agree."""
    from ..style_defaults import default_guide, without_checks
    fields: dict = (glossary.gate_terms() if terms and glossary is not None
                    else {})
    return GateConfig(source_lang=source_lang or "", target_lang=locale,
                      style_guide=without_checks(
                          default_guide(source_lang or "", locale)),
                      **fields)


def segment_terms(glossary: Optional[Glossary], segment: dict,
                  target: str, *, source_lang: str = "",
                  locale: str = "") -> List[dict]:
    """The glossary terms this segment's source is subject to, longest
    first, each with whether `target` follows it — judged as the gate
    judges it (declared forms, approved variants, capitalization)."""
    if glossary is None:
        return []
    cfg = gate_config(glossary, source_lang=source_lang,
                      locale=locale or glossary.locale)
    morphology = getattr(cfg.style_guide, "morphology", None)
    brief = glossary.brief_for([source_of(segment)])
    return [{
        "term": t.term, "translation": t.translation, "type": t.type,
        "locked": t.locked,
        "in_target": bool(t.translation) and locked_in_target(
            t.translation, target, cfg.target_lang, morphology=morphology,
            variants=cfg.term_variants.get(t.term, ()),
            forms=cfg.term_forms.get(t.term),
            case=cfg.term_case.get(t.term, "context")),
    } for t in brief.terms]


def tm_breaks(glossary: Optional[Glossary], segment: dict, target: str, *,
              source_lang: str, locale: str) -> Dict[str, str]:
    """How a TM match's translation breaks the glossary for this segment:
    locked term → required rendering, or term → 'not "<banned>"' (#168). The editor warns on these —
    a 100% match is not a correct translation if it breaks the glossary."""
    if glossary is None or not target:
        return {}
    cfg = gate_config(glossary, source_lang=source_lang, locale=locale)
    return glossary_breaches(source_of(segment), target, cfg)


def check(segment: dict, target: str, *, kind: str, source_lang: str,
          locale: str, glossary: Optional[Glossary]) -> List[dict]:
    """Deterministic QA findings for `target`, as plain dicts.

    Glossary sessions skip the term check: the session IS the glossary, and
    holding a term to its own old rendering would flag every edit."""
    cfg = gate_config(glossary, source_lang=source_lang, locale=locale,
                      terms=kind != "glossary")
    # A glossary segment's `domain` holds the TERM type (role, item…), not
    # a string domain, so it must not select domain style rules.
    findings = run_gate(segment["uid"], source_of(segment), target, cfg,
                        domain=segment.get("domain") if kind == "sentence"
                        else None)
    return [{"bug_type": f.bug_type.value, "severity": f.severity.value,
             "message": f.message, "evidence": f.evidence,
             "suggested_fix": f.suggested_fix, "source": "qa"}
            for f in findings]


def has_high(findings: List[dict]) -> bool:
    return any(f.get("severity") == "high" for f in findings)
