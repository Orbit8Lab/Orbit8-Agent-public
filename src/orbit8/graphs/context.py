"""Stage 2 — Context: two agents, map-parallel (design §2).

The Style branch and the Classify branch fan out from START and join at the
end of the graph — neither depends on the other.

Domain classification ships as a rules-based v0 (design §8): domain labels
for game strings are substantially predictable from key naming conventions
(`UI_`, `ITEM_`, `DLG_`, …), which delivers most of the routing value with
the LLM classifier upgrading precision later. Safety property: the
classifier fails EXPENSIVE — a low-confidence label routes to MTPE, never
away from it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple, TypedDict

from langgraph.graph import END, START, StateGraph

from .. import agents
from ..llm import Provider, model_fingerprint
from ..memory import RunDB
from ..schemas import (Domain, DomainLabelItem, DomainLabels, PathRuleSwitch,
                       StyleBrief, UniqueString)

# Key-prefix conventions → (domain, confidence).
KEY_RULES: List[Tuple[str, Domain, float]] = [
    (r"^(UI|BTN|MENU|HUD|OPT)[_.]", Domain.UI, 0.9),
    (r"^(DLG|DIALOG|STORY|CHAT|NPC)[_.]", Domain.DIALOGUE, 0.9),
    (r"^(MAP|LOC|ZONE|AREA)[_.]", Domain.MAP, 0.9),
    (r"^(ITEM|SKILL|WEAPON|DESC|CARD)[_.]", Domain.ITEM_DESC, 0.9),
    (r"^(SYS|ERR|MAIL|NOTIF|MSG)[_.]", Domain.SYSTEM, 0.9),
    (r"^(MKT|STORE|PROMO|AD)[_.]", Domain.MARKETING, 0.9),
]
FALLBACK = (Domain.UI, 0.5)   # below the MTPE threshold on purpose (§8)


#: Share of strings left on the fallback label above which CONTEXT fails
#: loudly instead of passing "ui, 0.5" for most of the corpus downstream.
MAX_FALLBACK_SHARE = 0.5
MIN_STRINGS_FOR_FALLBACK_CHECK = 20


class ClassificationFailed(RuntimeError):
    """Too many strings could not be classified (#38)."""


def classify_uniques(uniques: List[UniqueString], *, provider=None,
                     on_progress=None,
                     others: Optional[DomainLabels] = None,
                     ) -> Tuple[DomainLabels, Optional[str]]:
    """One label per unique string, keyed by uid (#38).

    Engine location (a .po `#:` comment, carried as context) and key
    conventions decide what they can; with a provider, only the strings
    left on the fallback go to the AI classifier (`classify.classify_batch`,
    the same precedence the external-LQA path uses). Without a provider
    (dry run) the result is rules-only, as before.

    A path rule that does not hold on these strings (#165: the `UI` folder
    deciding 43% of a project, lore included) is dropped with a warning
    and its strings go to the AI; `DomainLabels.switched_to_ai` says which
    rule and why, and each such label carries a note.

    `others` are the labels of the project's other strings when only some
    are classified (a new version's, #125): the rule check measures the
    whole project, a rule dropped before stays dropped, and the result's
    `switched_to_ai` holds the earlier entries merged with new ones.

    Returns the labels and a fingerprint when the AI took part.
    """
    from ..classify import NAME_TYPES, classify_batch, merge_switches
    entries = [(u.uid, u.text, u.context or "") for u in uniques]
    key_of = {u.uid: (u.keys[0] if u.keys else "") for u in uniques}
    # Key rules match the GAME key, not our uid: classify each unique by
    # its first key, then file the label under the uid.
    mine = {u.uid for u in uniques}
    rest = [i for i in (others.items if others else []) if i.key not in mine]
    earlier = [s.model_dump(mode="json")
               for s in (others.switched_to_ai if others else [])]
    by_rule: Dict[str, int] = {}
    for item in rest:
        if item.source == "location" and item.domain in NAME_TYPES:
            by_rule[item.domain.value] = by_rule.get(item.domain.value, 0) + 1
    by_key = classify_batch(
        [(key_of[uid] or uid, text, location)
         for uid, text, location in entries],
        provider=provider, on_progress=on_progress,
        others_total=len(rest), others_by_rule=by_rule,
        rejected_before=earlier)
    items = []
    for uid, _text, _loc in entries:
        label = by_key[key_of[uid] or uid]
        items.append(DomainLabelItem(key=uid, domain=label.domain,
                                     confidence=label.confidence,
                                     source=label.source, note=label.note))
    fingerprint = None
    if provider is not None and any(i.source == "llm" for i in items):
        fingerprint = model_fingerprint(provider, agents.CLASSIFY_SYSTEM)
    switched = [PathRuleSwitch.model_validate(entry) for entry in
                merge_switches(earlier, by_key.switched_to_ai)]
    return DomainLabels(items=items, switched_to_ai=switched), fingerprint


def fallback_share(labels: DomainLabels) -> float:
    if not labels.items:
        return 0.0
    return sum(1 for i in labels.items if i.source == "fallback") / len(
        labels.items)


def classify_rules_v0(uniques: List[UniqueString]) -> DomainLabels:
    items = []
    for unique in uniques:
        key = unique.keys[0] if unique.keys else ""
        domain, confidence = FALLBACK
        for pattern, rule_domain, rule_conf in KEY_RULES:
            if re.match(pattern, key, flags=re.I):
                domain, confidence = rule_domain, rule_conf
                break
        items.append(DomainLabelItem(key=unique.uid, domain=domain,
                                     confidence=confidence))
    return DomainLabels(items=items)


class ContextState(TypedDict, total=False):
    style_brief: Optional[dict]
    style_fingerprint: Optional[str]
    labels: Optional[dict]
    labels_fingerprint: Optional[str]


@dataclass
class ContextConfig:
    game: str
    source_lang: str
    target_locales: List[str]
    sample_size: int = 40
    # On by default since #38: with only key-prefix rules, a .po whose
    # keys follow no convention labelled every string "ui, 0.5", which
    # routed all of them to MTPE and out of LQA.
    llm_classifier: bool = True
    client_notes: Optional[str] = None
    dry_run: bool = False


def build_context_graph(provider: Provider, cfg: ContextConfig,
                        uniques: List[UniqueString]):
    def style(_: ContextState) -> dict:
        if cfg.dry_run:
            brief = StyleBrief(genre=["unknown"], sample_size=0,
                               per_locale_notes={loc: "" for loc in cfg.target_locales})
            return {"style_brief": brief.model_dump(mode="json"),
                    "style_fingerprint": None}
        samples = sorted((u.text for u in uniques), key=len)[:cfg.sample_size]
        brief, fingerprint = agents.analyze_style(
            provider, samples, game=cfg.game, source_lang=cfg.source_lang,
            target_locales=cfg.target_locales, client_notes=cfg.client_notes)
        return {"style_brief": brief.model_dump(mode="json"),
                "style_fingerprint": fingerprint}

    def classify(_: ContextState) -> dict:
        labels, fingerprint = classify_uniques(
            uniques, provider=None if cfg.dry_run or not cfg.llm_classifier
            else provider)
        return {"labels": labels.model_dump(mode="json"),
                "labels_fingerprint": fingerprint}

    graph = StateGraph(ContextState)
    graph.add_node("style", style)
    graph.add_node("classify", classify)
    graph.add_edge(START, "style")       # parallel branches:
    graph.add_edge(START, "classify")    # neither depends on the other
    graph.add_edge("style", END)
    graph.add_edge("classify", END)
    return graph


def run_context_stage(provider: Provider, cfg: ContextConfig,
                      uniques: List[UniqueString], run_db: RunDB
                      ) -> Tuple[StyleBrief, DomainLabels, Dict[str, Optional[str]]]:
    compiled = build_context_graph(provider, cfg, uniques).compile()
    state = compiled.invoke({})
    brief = StyleBrief.model_validate(state["style_brief"])
    labels = DomainLabels.model_validate(state["labels"])
    share = fallback_share(labels)
    if (not cfg.dry_run and cfg.llm_classifier
            and len(labels.items) >= MIN_STRINGS_FOR_FALLBACK_CHECK
            and share > MAX_FALLBACK_SHARE):
        dropped = "".join(
            f" The path rule {s.rule} was dropped for this project "
            f"({s.reason}), so its {s.strings} strings needed the AI too."
            for s in labels.switched_to_ai)
        raise ClassificationFailed(
            f"{share:.0%} of {len(labels.items)} strings could not be "
            f"classified (no engine location, key convention or AI label)."
            f"{dropped} "
            f"Downstream this routes them to MTPE with generic rubrics. "
            f"Check the AI provider and resume; the run log has the "
            f"failed batches.")
    for item in labels.items:           # labels land in the run DB, not state
        run_db.label(item.key, item.domain, item.confidence)
    return brief, labels, {"style": state.get("style_fingerprint"),
                           "classify": state.get("labels_fingerprint")}
