"""Stage 3 — Localization Asset: whole-corpus term candidates, judged by the
Terminologist, + deterministic health check, ending at gate G1 (asset
lock).

Linear two-step pipeline, so a plain stage function — not a LangGraph graph
(same §2 reasoning as ingest: no control loop, no checkpoint value).

The Terminologist's output is STAGED (glossary_delta artifact + review
sheet); nothing enters the locked T1 glossary until a human approves G1.
After G1 the glossary file is frozen — no code path in this package writes
to it again (design §7).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .. import agents, term_mining
from ..gate_checks import term_in_text
from ..llm import Provider
from ..schemas import (GlossaryDelta, HealthIssue, HealthReport, TermConflict,
                       TermProposal, UniqueString)


@dataclass
class AssetConfig:
    game: str
    source_lang: str
    target_locales: List[str]
    #: Candidates the terminologist judges per call.
    judge_batch: int = 40
    genre: str = ""
    dry_run: bool = False


def candidate_cap(strings: int) -> int:
    """How many mined candidates the AI judges, scaled to the job (half
    its strings, 150 to 1200). The rest are counted in the delta's stats,
    never dropped silently."""
    return max(150, min(1200, strings // 2))


#: The share of the room kept for candidates seen only inside longer
#: strings, so frequent concepts (感染, a stat named mid-sentence) are
#: judged however many labels the job has.
INSIDE_SHARE = 1 / 3


def _as_label(c: "term_mining.Candidate") -> bool:
    """Used on its own somewhere: a whole string, or set off in quotes or
    brackets. Names of bosses, places, spells and items mostly are."""
    return bool(c.standalone or c.enclosed)


def select_candidates(mined: List["term_mining.Candidate"], cap: int
                      ) -> List["term_mining.Candidate"]:
    """The candidates the AI judges, in mined order. Candidates used as a
    label come first: on a live run the terminologist kept 69% of them
    against 17% of those seen only inside sentences, and ranking by
    frequency alone left named things used once (a boss, a village, a
    spell) below sentence fragments seen six times. A share of the room
    still goes to the strongest of the rest."""
    labels = [c for c in mined if _as_label(c)]
    inside = [c for c in mined if not _as_label(c)]
    room_inside = min(len(inside), int(cap * INSIDE_SHARE))
    take = labels[:cap - room_inside]
    take += inside[:cap - len(take)]
    chosen = {id(c) for c in take}
    return [c for c in mined if id(c) in chosen]


# Targets where a compound's rendering should contain its part's: 铁
# inside 铁剑, Herb inside Herb Station. Elsewhere case endings make this
# unreliable.
_COMPOUND_LOCALES = ("zh", "ja", "ko", "en")


def _decided(known_terms) -> Dict[str, Dict[str, str]]:
    """known terms as term → {locale: rendering}; a bare list has none."""
    if not known_terms:
        return {}
    if isinstance(known_terms, dict):
        return {t: dict(r or {}) for t, r in known_terms.items()}
    return {t: {} for t in known_terms}


def run_asset_stage(provider: Provider, cfg: AssetConfig,
                    uniques: List[UniqueString],
                    known_terms=None,
                    domains: Optional[Dict[str, str]] = None
                    ) -> Tuple[GlossaryDelta, Optional[str]]:
    """Whole-corpus candidates (term_mining), judged and translated by the
    terminologist in batches, then one consolidation pass (#143).

    `known_terms`: decided terms (client glossaries, the locked glossary
    of an earlier round) as term → {locale: rendering}, or a list.
    `domains`: uid → string type, shown with each candidate."""
    if cfg.dry_run:
        return GlossaryDelta(), None
    decided = _decided(known_terms)
    texts = [u.text for u in uniques]
    types = [(domains or {}).get(u.uid) for u in uniques] if domains else None
    mined = term_mining.mine(texts, types, decided=decided)
    shown = select_candidates(mined, candidate_cap(len(texts)))
    from ..progress import current
    live = current()
    live.activity("Choosing glossary terms",
                  total=-(-len(shown) // cfg.judge_batch))
    fingerprint: Optional[str] = None
    verdicts: Dict[int, object] = {}
    unanswered = 0
    for start in range(0, len(shown), cfg.judge_batch):
        live.tick()
        chunk = list(range(start, min(start + cfg.judge_batch, len(shown))))
        for attempt in (1, 2):
            got, fingerprint = _judge(provider, cfg, shown, chunk, decided)
            verdicts.update(got)
            chunk = [i for i in chunk if i not in got]
            if not chunk:
                break
        # Asked twice and still not answered: counted, not guessed.
        unanswered += len(chunk)
    proposals: List[TermProposal] = []
    kept: List[Tuple[term_mining.Candidate, TermProposal]] = []
    for i, c in enumerate(shown):
        v = verdicts.get(i)
        if v is None or not v.keep:
            continue
        proposal = TermProposal(
            term=c.term, type=v.type, frequency=c.freq,
            proposed={loc: (v.proposed.get(loc) or "").strip()
                      for loc in cfg.target_locales},
            context_sample=c.examples[0] if c.examples else None)
        proposals.append(proposal)
        kept.append((c, proposal))
    delta = GlossaryDelta(
        new_terms=proposals,
        conflicts=consolidate(kept, decided, cfg.target_locales),
        stats={"strings": len(texts), "mined": len(mined),
               "judged": len(shown), "kept": len(proposals),
               "left_out": len(mined) - len(shown),
               "unanswered": unanswered,
               "untranslated": sum(1 for p in proposals
                                   if not all(p.proposed.values()))})
    return delta, fingerprint


def _judge(provider: Provider, cfg: AssetConfig,
           shown: List["term_mining.Candidate"], chunk: List[int],
           decided: Dict[str, Dict[str, str]]):
    """One terminologist call over `chunk` (indices into `shown`),
    renumbered from 0 for the model and mapped back."""
    payload = []
    for n, i in enumerate(chunk):
        c = shown[i]
        item = {"i": n, "term": c.term, "freq": c.freq,
                "alone": c.standalone}
        if c.domains:
            item["in"] = term_mining.describe_domains(c)
        item["examples"] = c.examples[:2]
        payload.append(item)
    inside = {t: r for t, r in decided.items()
              if any(t.lower() in shown[i].term.lower()
                     and term_in_text(t, shown[i].term) for i in chunk)}
    result, fingerprint = agents.judge_terms(
        provider, payload, game=cfg.game, source_lang=cfg.source_lang,
        target_locales=cfg.target_locales, decided=inside, genre=cfg.genre)
    got = {chunk[v.i]: v for v in result.terms if 0 <= v.i < len(chunk)}
    return got, fingerprint


def consolidate(kept: List[Tuple["term_mining.Candidate", TermProposal]],
                decided: Dict[str, Dict[str, str]],
                locales: List[str]) -> List[TermConflict]:
    """One pass across every batch (#143): what a person must rule on at
    G1 that no single batch could see.

    - variant_cluster: the source spells a term more than one way.
    - compound_mismatch / decided_inside: a term inside a longer one is
      rendered differently there (zh/ja/ko/en targets).
    - series_mismatch: terms that share a part (一级太刀, 一级长枪) render
      that part differently (Lv.1 Tachi, Tier 1 Spear)."""
    conflicts: List[TermConflict] = []
    for c, p in kept:
        variants = c.variants()
        if variants:
            conflicts.append(TermConflict(
                term=p.term, issue="variant_cluster", variants=variants,
                recommendation=(
                    f"The source writes this {len(variants)} ways; the "
                    f"glossary matches {p.term!r} as written. Pick one "
                    f"spelling for the source, or add the others as "
                    f"forms.")))
    renders: Dict[str, Dict[str, str]] = {p.term: p.proposed for _, p in kept}
    whose = {p.term: "extracted" for _, p in kept}
    for term, r in decided.items():
        if r:
            renders.setdefault(term, r)
            whose[term] = "decided"
    compound = [loc for loc in locales
                if loc.split("-")[0].lower() in _COMPOUND_LOCALES]
    for _, longer in kept:
        for part, part_r in renders.items():
            if (part == longer.term or len(part) >= len(longer.term)
                    or part.lower() not in longer.term.lower()
                    or not term_in_text(part, longer.term)):
                continue
            for loc in compound:
                a, b = part_r.get(loc, ""), longer.proposed.get(loc, "")
                if a and b and a.lower() not in b.lower():
                    decided_part = whose[part] == "decided"
                    conflicts.append(TermConflict(
                        term=longer.term,
                        issue="decided_inside" if decided_part
                        else "compound_mismatch",
                        variants=[f"{part} → {a}", f"{longer.term} → {b}"],
                        recommendation=(
                            f"{longer.term!r} contains {part!r}"
                            + (" (a decided term)" if decided_part else "")
                            + f", but its {loc} rendering does not use "
                            f"{a!r}. Use it, or note why not.")))
    conflicts += _series_conflicts(kept, renders, locales)
    return conflicts


# Joiners left at the edge when a part's rendering is taken out of a
# compound's: "Lv.1 Tachi" - "Tachi", "魔法の巻物" - "巻物".
_JOINERS = " \t-–·・の的"


def _series_conflicts(kept: List[Tuple["term_mining.Candidate", TermProposal]],
                      renders: Dict[str, Dict[str, str]],
                      locales: List[str]) -> List[TermConflict]:
    """Terms built from one shared part plus another known term (一级 +
    太刀, 一级 + 长枪). Taking the known term's rendering out of each
    compound's leaves how the shared part was rendered there; when those
    differ, every term in the series is flagged. A compound whose
    rendering does not contain its other part's tells nothing here (the
    compound check reports it)."""
    series: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
    for _, p in kept:
        for rest in renders:
            if rest == p.term or len(rest) >= len(p.term):
                continue
            if p.term.endswith(rest):
                shared = ("before", p.term[:-len(rest)])
            elif p.term.startswith(rest):
                shared = ("after", p.term[len(rest):])
            else:
                continue
            if shared[1].strip() and shared[1].strip() not in renders:
                series.setdefault(shared, []).append((p.term, rest))
    conflicts: List[TermConflict] = []
    for (_, part), members in sorted(series.items()):
        if len({t for t, _ in members}) < 2:
            continue
        for loc in locales:
            seen: Dict[str, List[Tuple[str, str]]] = {}
            for term, rest in members:
                whole = (renders[term].get(loc) or "").strip()
                inner = (renders[rest].get(loc) or "").strip()
                at = whole.lower().find(inner.lower()) if inner else -1
                if at < 0:
                    continue
                left = (whole[:at] + whole[at + len(inner):]).strip(_JOINERS)
                if left:
                    seen.setdefault(left.lower(), []).append((term, whole))
            if len(seen) < 2:
                continue
            flagged = [tw for tws in seen.values() for tw in tws]
            shown = [f"{t} → {w}" for t, w in flagged]
            forms = ", ".join(repr(k) for k in seen)
            for term in sorted({t for t, _ in flagged}):
                conflicts.append(TermConflict(
                    term=term, issue="series_mismatch", variants=shown,
                    recommendation=(
                        f"{part.strip()!r} is rendered {forms} across "
                        f"these {loc} terms. Pick one and use it in "
                        f"all of them.")))
    return conflicts


def health_check(t1_terms: Dict[str, dict], locale: str,
                 corpus: List[str]) -> HealthReport:
    """Deterministic glossary health (blockers stop G1; agent sweeps may
    only ever add warnings)."""
    blockers: List[HealthIssue] = []
    warnings: List[HealthIssue] = []

    rendering_of: Dict[str, str] = {}
    for term, entry in t1_terms.items():
        translation = (entry.get("translation") or "").strip()
        if not translation:
            blockers.append(HealthIssue(
                check="empty_translation", term=term,
                message=f"term {term!r} has no {locale} rendering"))
            continue
        if translation in rendering_of.values():
            other = next(t for t, r in rendering_of.items()
                         if r == translation)
            warnings.append(HealthIssue(
                check="collision", term=term,
                message=f"{term!r} and {other!r} share the rendering "
                        f"{translation!r} — confusable in-game"))
        rendering_of[term] = translation

    hits = sum(1 for term in t1_terms
               if any(term_in_text(term, text) for text in corpus))
    for term in t1_terms:
        if corpus and not any(term_in_text(term, text) for text in corpus):
            warnings.append(HealthIssue(
                check="zero_coverage", term=term,
                message=f"{term!r} never occurs in the source corpus"))

    return HealthReport(
        blockers=blockers, warnings=warnings,
        stats={"terms": float(len(t1_terms)),
               "coverage_pct": round(100 * hits / len(t1_terms), 1)
               if t1_terms else 0.0})


def build_t1_from_delta(delta: GlossaryDelta, locale: str) -> Dict[str, dict]:
    """Assemble the staged T1 layer for one locale from extraction output.
    This is the artifact a human reviews and locks at G1."""
    terms: Dict[str, dict] = {}
    for proposal in delta.new_terms:
        rendering = proposal.proposed.get(locale, "")
        terms[proposal.term] = {
            "translation": rendering,
            "type": proposal.type,
            "context_sample": proposal.context_sample,
        }
    return terms
