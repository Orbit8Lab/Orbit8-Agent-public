"""#143 part 2: glossary extraction from the whole corpus.

Candidates are mined by code (real frequency, verbatim spans, variants
merged), the terminologist only judges and translates them, and one pass
across batches finds what no batch could see."""
from __future__ import annotations

import json
import re

from orbit8 import term_mining
from orbit8.graphs.asset import (AssetConfig, candidate_cap, consolidate,
                                 run_asset_stage, select_candidates)
from orbit8.schemas import TermJudgement, TermProposal, UniqueString

EN = [
    "Equip the Iron Sword before you enter the Ashen Vale.",
    "Iron Sword",
    "The Iron Sword breaks after 20 hits.",
    "Sell your Iron Swords to the smith.",
    "Welcome to the Ashen Vale, traveller.",
    "The Ashen Vale is cursed.",
    "Cast <b>Fireball</b> to deal {0} damage.",
    "Fire-ball costs 5 mana.",
    "Fireball",
    "Press OK to continue.",
    "Your health is low.",
    "Your health is restored.",
    "Health",
]


def _terms(cands):
    return {c.term: c for c in cands}


def test_english_candidates_carry_real_evidence():
    found = _terms(term_mining.mine(EN))
    sword = found["Iron Sword"]
    # plural folded in: four strings use it, one of them alone
    assert sword.freq == 4 and sword.standalone == 1
    assert sword.variants() == ["Iron Sword", "Iron Swords"]
    assert found["Ashen Vale"].freq == 3
    # markup stripped, hyphen and spacing variants are one candidate
    assert "Fireball" in found and found["Fireball"].freq == 3
    assert set(found["Fireball"].variants()) == {"Fireball", "Fire-ball"}
    # "Iron" lives inside "Iron Sword": dominated, gone
    assert "Iron" not in found and "Vale" not in found
    # stop words never start or end a term
    assert not any(t.split()[0].lower() in term_mining.STOP_WORDS
                   or t.split()[-1].lower() in term_mining.STOP_WORDS
                   for t in found)


def test_strongest_first_and_generic_words_rank_low():
    ranked = [c.term for c in term_mining.mine(EN)]
    assert ranked.index("Iron Sword") < ranked.index("health")
    assert "OK" not in ranked[:3]


def test_chinese_candidates_use_han_ngrams():
    zh = ["装备传说之剑后进入灰烬谷。", "传说之剑", "传说之剑可以出售。",
          "欢迎来到灰烬谷！", "【灰烬谷】已解锁"]
    found = _terms(term_mining.mine(zh))
    assert found["传说之剑"].standalone == 1 and found["传说之剑"].freq == 3
    assert found["灰烬谷"].freq == 3 and found["灰烬谷"].enclosed == 1


def test_latin_terms_inside_chinese_are_found():
    found = _terms(term_mining.mine(["击败BOSS获得奖励", "BOSS血量提升",
                                     "挑战BOSS"]))
    # the one at the start of its string is not evidence of a name
    assert found["BOSS"].freq == 3 and found["BOSS"].capitalized == 2


def test_decided_terms_are_not_mined_again():
    found = _terms(term_mining.mine(EN, decided=["iron swords"]))
    assert "Iron Sword" not in found and "Ashen Vale" in found


def test_string_types_are_counted():
    types = ["dialogue", "item", "item", "item"] + ["dialogue"] * 9
    sword = _terms(term_mining.mine(EN, types))["Iron Sword"]
    assert term_mining.describe_domains(sword) == "item 3, dialogue 1"


# ------------------------------------------------------------- the stage

class Terminologist:
    """Keeps every candidate except generic words; renders it as 【term】.
    Optionally forgets some answers, or renders some terms oddly."""
    name, model = "scripted", "t"

    def __init__(self, drop=("health", "OK"), forget=(), render=None):
        self.drop, self.forget = set(drop), set(forget)
        self.render = render or {}
        self.calls = []
        self.tokens_spent = 0.0

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        self.calls.append(user)
        cands = [json.loads(line) for line in user.split("**CANDIDATES:**\n", 1)[1]
                 .split("\n\nAnswer every candidate")[0].splitlines()]
        out = []
        for c in cands:
            if c["term"] in self.forget:
                continue
            keep = c["term"] not in self.drop
            out.append({"i": c["i"], "keep": keep, "type": "Weapon",
                        "proposed": {"zh": self.render.get(c["term"],
                                                           f"【{c['term']}】")}})
        return json.dumps({"terms": out}, ensure_ascii=False)


def _uniques(texts):
    return [UniqueString(uid=f"u{i:04d}", text=t, keys=[f"k{i}"])
            for i, t in enumerate(texts)]


def _cfg(**kw):
    return AssetConfig(game="G", source_lang="en", target_locales=["zh"], **kw)


def test_the_stage_judges_mined_candidates_with_real_frequency():
    provider = Terminologist()
    delta, _ = run_asset_stage(provider, _cfg(), _uniques(EN))
    terms = {p.term: p for p in delta.new_terms}
    assert terms["Iron Sword"].frequency == 4
    assert terms["Iron Sword"].proposed == {"zh": "【Iron Sword】"}
    assert terms["Iron Sword"].type == "other"   # not a known type
    assert "health" not in terms
    # every kept term occurs in the source as written
    assert all(term_mining.occurs(t, EN) for t in terms)
    assert delta.stats["kept"] == len(terms) and delta.stats["unanswered"] == 0
    clusters = {c.term: c for c in delta.conflicts if c.issue == "variant_cluster"}
    assert set(clusters) >= {"Iron Sword", "Fireball"}


def test_candidates_go_in_batches_and_forgotten_ones_are_asked_again():
    provider = Terminologist(forget={"Ashen Vale"})
    delta, _ = run_asset_stage(provider, _cfg(judge_batch=3), _uniques(EN))
    assert all(len(re.findall(r'^\{"i"', u.split("**CANDIDATES:**", 1)[1], re.M)) <= 3
               for u in provider.calls)
    asked_again = [u for u in provider.calls if '"term": "Ashen Vale"' in u]
    assert len(asked_again) == 2
    assert delta.stats["unanswered"] == 1
    assert "Ashen Vale" not in {p.term for p in delta.new_terms}


def test_decided_terms_inside_candidates_are_shown_with_their_rendering():
    provider = Terminologist(render={"Iron Sword": "铁之剑"})
    delta, _ = run_asset_stage(
        provider, _cfg(), _uniques(EN + ["The Iron Sword of Dawn is lost."] * 1
                                   + ["Find the Iron Sword of Dawn."]),
        known_terms={"Iron Sword": {"zh": "铁剑"}})
    assert "Iron Sword" not in {p.term for p in delta.new_terms}
    call = next(u for u in provider.calls if "Iron Sword of Dawn" in u)
    assert "- Iron Sword → zh: 铁剑" in call
    mismatch = [c for c in delta.conflicts if c.issue == "decided_inside"]
    assert mismatch and mismatch[0].term == "Iron Sword of Dawn"
    assert mismatch[0].variants == ["Iron Sword → 铁剑",
                                    "Iron Sword of Dawn → 【Iron Sword of Dawn】"]


def test_a_compound_rendered_without_its_part_is_flagged():
    texts = ["Ashen Vale", "Ashen Vale Gate", "Open the Ashen Vale Gate.",
             "Ashen Vale Gate opens at dawn.", "Ashen Vale is quiet."]
    provider = Terminologist(render={"Ashen Vale": "灰烬谷",
                                     "Ashen Vale Gate": "余烬之门"})
    delta, _ = run_asset_stage(provider, _cfg(), _uniques(texts))
    issues = [(c.issue, c.term) for c in delta.conflicts]
    assert ("compound_mismatch", "Ashen Vale Gate") in issues


def test_no_compound_check_for_inflected_targets():
    texts = ["Ashen Vale", "Ashen Vale Gate", "Open the Ashen Vale Gate.",
             "Ashen Vale Gate opens at dawn.", "Ashen Vale is quiet."]

    class De(Terminologist):
        def complete(self, system, user, **kw):
            return super().complete(system, user, **kw).replace('"zh"', '"de"')
    cfg = AssetConfig(game="G", source_lang="en", target_locales=["de"])
    delta, _ = run_asset_stage(De(), cfg, _uniques(texts))
    assert not [c for c in delta.conflicts if c.issue == "compound_mismatch"]


def test_the_number_judged_scales_and_the_rest_is_counted():
    assert candidate_cap(100) == 150 and candidate_cap(2000) == 1000
    assert candidate_cap(100_000) == 1200
    texts = [f"Rune{n:03d} Stone" for n in range(200)]
    provider = Terminologist()
    delta, _ = run_asset_stage(provider, _cfg(), _uniques(texts))
    assert delta.stats["judged"] == 150
    assert delta.stats["left_out"] == delta.stats["mined"] - 150 > 0


def test_unknown_types_become_other_and_known_ones_stay():
    assert TermJudgement(i=0, keep=True, type="Ability").type == "ability"
    assert TermJudgement(i=0, keep=True, type="Weapon").type == "other"


def test_dry_run_calls_nothing():
    provider = Terminologist()
    delta, _ = run_asset_stage(provider, _cfg(dry_run=True), _uniques(EN))
    assert delta.new_terms == [] and provider.calls == []


def test_the_chat_knows_how_the_proposals_were_found(tmp_path):
    from orbit8.controller import Job
    from orbit8.orchestrator import ChatOrchestrator
    from orbit8.schemas import GlossaryDelta, IntakeBrief, TermConflict
    source = tmp_path / "s.json"
    source.write_text('{"K": "Iron Sword"}', encoding="utf-8")
    job = Job.init(tmp_path / "jobs", "j1", intake=IntakeBrief(
        game="G", source_lang="en", target_locales=["zh"]),
        source_files=[str(source)])
    job.store.write(3, "glossary_delta", GlossaryDelta(
        conflicts=[TermConflict(term="Iron Sword", issue="variant_cluster",
                                variants=["Iron Sword", "Iron Swords"],
                                recommendation="pick one")],
        stats={"strings": 1200, "mined": 900, "judged": 300, "kept": 80,
               "left_out": 600, "unanswered": 0, "untranslated": 0}),
        produced_by="test")
    facts = ChatOrchestrator(job, provider=None, operator="t",
                             dry_run=True)._job_facts()
    assert ("glossary extraction: 900 candidate terms mined from all 1200 "
            "unique strings; the terminologist judged the strongest 300 and "
            "kept 80; 600 weaker candidates were not judged; for review at "
            "G1: 1 variant_cluster") in facts


# ------------------------------------------------- after the first live run

def _cand(term, freq, alone=0):
    return term_mining.Candidate(term=term, hits=set(range(freq)),
                                 standalone=alone)


def test_names_used_once_are_judged_before_frequent_fragments():
    """The live run left a boss, a village and a spell (each a string of
    its own, used once) below fragments seen six times inside sentences."""
    fragments = [_cand(f"法使用{n}", 6) for n in range(10)]
    names = [_cand(f"石像领主{n}", 1, alone=1) for n in range(10)]
    mined = fragments + names                  # the order mine() ranks them
    picked = select_candidates(mined, 9)
    assert [c.term for c in picked if c.standalone] == [
        f"石像领主{n}" for n in range(6)]
    # a third of the room still goes to the strongest of the rest, and
    # the picked keep the mined order
    assert [c.term for c in picked][:3] == ["法使用0", "法使用1", "法使用2"]
    assert len(picked) == 9


def test_unused_room_goes_to_the_other_kind():
    few = [_cand("剑", 9, alone=1)]
    rest = [_cand(f"短语{n}", 5) for n in range(20)]
    assert len(select_candidates(few + rest, 10)) == 10
    labels = [_cand(f"名{n}", 1, alone=1) for n in range(20)]
    assert len(select_candidates(labels + rest[:1], 10)) == 10


def _kept(renders):
    return [(_cand(t, 3), TermProposal(term=t, proposed=r))
            for t, r in renders.items()]


def test_a_shared_part_rendered_two_ways_flags_the_series():
    kept = _kept({
        "弯刀": {"en": "Scimitar"}, "长枪": {"en": "Spear"},
        "双手锤": {"en": "Two-Handed Hammer"},
        "一级弯刀": {"en": "Lv.1 Scimitar"}, "一级长枪": {"en": "Tier 1 Spear"},
        "一级双手锤": {"en": "Tier 1 Two-Handed Hammer"},
    })
    series = [c for c in consolidate(kept, {}, ["en"])
              if c.issue == "series_mismatch"]
    assert {c.term for c in series} == {"一级弯刀", "一级长枪", "一级双手锤"}
    assert "'lv.1', 'tier 1'" in series[0].recommendation
    assert "一级弯刀 → Lv.1 Scimitar" in series[0].variants


def test_a_consistent_series_is_not_flagged():
    kept = _kept({
        "弯刀": {"en": "Scimitar", "ja": "曲刀"}, "长枪": {"en": "Spear", "ja": "槍"},
        "一级弯刀": {"en": "Lv.1 Scimitar", "ja": "曲刀Lv.1"},
        "一级长枪": {"en": "Lv.1 Spear", "ja": "槍Lv.1"},
    })
    assert not consolidate(kept, {}, ["en", "ja"])


def test_english_compounds_are_checked_ignoring_case():
    kept = _kept({"长剑": {"en": "Long Sword"},
                  "一级长剑": {"en": "Lv.1 Longsword"},
                  "草药": {"en": "Herb"}, "草药台": {"en": "herb station"}})
    issues = [(c.issue, c.term) for c in consolidate(kept, {}, ["en"])]
    assert issues == [("compound_mismatch", "一级长剑")]
