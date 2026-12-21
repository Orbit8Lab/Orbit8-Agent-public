"""A nested glossary term must not be enforced inside a longer one.

A termbase legitimately contains a term inside a longer one: "Ember" and
"Ember Warden", "Tide Shard" and "Dusk Tide Shard", "Market" and
"Lantern Market". The gate checked every entry independently, so
"Find your Ember Warden" was held to BOTH "Ember Warden" -> 守望者
AND "Ember" -> 余烬 — and a correct translation was reported as a
terminology defect because 余烬 was absent.

One client termbase nests dozens of pairs this way, most of them
families that share a prefix (Dawn/Noon/Dusk/Night × Ember Warden / Tide
Shard), so the noise was systematic. On one zh-CN corpus about four in
five terminology findings (82%) were false positives.

Some nested cases passed by luck, not by logic: "Moss Patch" -> 苔藓地
satisfied the short "Moss" -> 苔藓 check because 苔藓 happens to be a
substring of 苔藓地. That is not something to rely on, and it fails the
moment a longer term's rendering does not contain the shorter one's.
"""
from __future__ import annotations

import pytest

from orbit8.gate_checks import GateConfig, applicable_terms, run_gate
from orbit8.schemas import BugType

# The shape of the problem: a termbase with nested terms.
LOCKED = {
    "ember": "余烬",
    "Warden": "守望者",
    "Ember Warden": "守望者",
    "Dusk Ember Warden": "暮之守望者",
    "Tide Shard": "潮汐碎片",
    "Dusk Tide Shard": "暮潮碎片",
    "Market": "集市",
    "Lantern Market": "灯笼夜市",
}


def _cfg():
    return GateConfig(source_lang="en", target_lang="zh-CN",
                      locked_terms=LOCKED)


def _types(source, target):
    return [f.bug_type for f in run_gate("k", source, target, _cfg())]


# ------------------------------------------------- which terms apply

def test_the_longest_term_claims_the_span():
    """"Ember" and "Warden" are inside "Ember Warden" and must not
    be required separately."""
    assert applicable_terms("Find your Ember Warden.", LOCKED) == {
        "Ember Warden": "守望者"}


def test_a_three_word_term_beats_a_two_word_one():
    assert applicable_terms("The Dusk Ember Warden awaits.",
                            LOCKED) == {"Dusk Ember Warden": "暮之守望者"}


def test_a_shorter_term_still_applies_where_it_stands_alone():
    """Suppression is per-SPAN, not per-string: the same word outside the
    longer term's span is still subject to its own rule."""
    got = applicable_terms("The ember fled from the Ember Warden.",
                           LOCKED)
    assert got == {"Ember Warden": "守望者", "ember": "余烬"}


def test_an_unnested_term_is_unaffected():
    assert applicable_terms("A lone ember appeared.", LOCKED) == {
        "ember": "余烬"}


def test_no_terms_in_the_source_means_none_apply():
    assert applicable_terms("Press start to continue.", LOCKED) == {}


def test_resolution_does_not_depend_on_dict_order():
    """The glossary is merged from three tiers, so its insertion order
    carries no meaning and must not decide which term wins."""
    forward = applicable_terms("Find your Ember Warden.", LOCKED)
    reversed_map = dict(reversed(list(LOCKED.items())))
    assert applicable_terms("Find your Ember Warden.",
                            reversed_map) == forward


def test_repeated_occurrences_are_each_resolved():
    got = applicable_terms(
        "The Ember Warden and the Dusk Ember Warden.", LOCKED)
    assert got == {"Dusk Ember Warden": "暮之守望者",
                   "Ember Warden": "守望者"}


# ------------------------------------------------- through the gate

@pytest.mark.parametrize("source,target", [
    ("Find your Ember Warden.", "找到你的守望者。"),
    ("The Dusk Ember Warden awaits.", "暮之守望者在等着你。"),
    ("Plant the Dusk Tide Shard.", "种下暮潮碎片。"),
    ("The Lantern Market begins!", "灯笼夜市开始了！"),
])
def test_a_correct_translation_of_a_nested_term_is_clean(source, target):
    """The regression: every one of these reported a terminology defect."""
    assert _types(source, target) == []


def test_a_real_defect_on_the_longer_term_is_still_caught():
    """Suppressing the short term must not suppress the long one."""
    assert _types("The Lantern Market begins!",
                  "灯会开始了！") == [BugType.TERMINOLOGY]


def test_a_real_defect_on_a_standalone_short_term_is_still_caught():
    assert _types("A lone ember appeared.",
                  "出现了一个东西。") == [BugType.TERMINOLOGY]


def test_the_shorter_term_is_enforced_outside_the_longer_span():
    assert _types("The ember fled from the Ember Warden.",
                  "东西逃离了守望者。") == [BugType.TERMINOLOGY]


def test_the_message_names_the_term_that_actually_applies():
    """Reporting 'ember' for a Ember Warden string sent the client to
    fix the wrong word."""
    findings = run_gate("k", "The Lantern Market begins!",
                        "灯会开始了！", _cfg())
    assert "Lantern Market" in findings[0].message
    assert "'Market'" not in findings[0].message


def test_a_lucky_substring_rendering_is_not_relied_on():
    """"Moss Patch" -> 苔藓地 used to pass only because 苔藓 is a
    substring of 苔藓地. With a rendering that shares nothing, the old
    behaviour would have flagged it; the new one must not."""
    locked = {"Moss": "苔藓", "Moss Patch": "青毯"}
    cfg = GateConfig(source_lang="en", target_lang="zh-CN",
                     locked_terms=locked)
    assert run_gate("k", "Collect a Moss Patch.", "收集青毯。", cfg) == []


# ------------------------------------------- what the model is shown

def _glossary():
    from orbit8.glossary import Glossary
    return Glossary.from_layers(
        "Hollowbrook", "zh-CN",
        t1={"terms": {term: {"translation": rendering, "locked": True}
                      for term, rendering in LOCKED.items()}})


def test_the_prompt_shows_only_the_governing_terms():
    """The other half of the same bug. A sentence containing "Dusk
    Ember Warden" showed the model SIX renderings — four of which do
    not apply — inviting the translator to write 余烬 inside 暮之守望者
    and the reviewer to file a defect when it is absent."""
    brief = _glossary().brief_for(
        ["Find your Dusk Ember Warden and plant the Dusk Tide Shard."])
    assert {t.term for t in brief.terms} == {"Dusk Ember Warden",
                                             "Dusk Tide Shard"}


def test_the_prompt_still_shows_a_standalone_shorter_term():
    brief = _glossary().brief_for(
        ["The ember fled from the Ember Warden."])
    assert {t.term for t in brief.terms} == {"Ember Warden", "ember"}


def test_a_batch_unions_each_strings_governing_terms():
    """Resolution is per string: a term suppressed in one line still
    applies in another line of the same batch."""
    brief = _glossary().brief_for(["A lone ember appeared.",
                                   "Find your Ember Warden."])
    assert {t.term for t in brief.terms} == {"Ember Warden", "ember"}


def test_the_prompt_and_the_gate_agree():
    """They must resolve identically, or the model is told to do one
    thing and graded on another."""
    text = "Find your Dusk Ember Warden."
    from_gate = set(applicable_terms(text, LOCKED))
    from_prompt = {t.term for t in _glossary().brief_for([text]).terms}
    assert from_gate == from_prompt


def test_longest_first_ordering_is_preserved():
    """Compound terms must still surface before their parts."""
    brief = _glossary().brief_for(
        ["The ember fled from the Ember Warden."])
    assert [t.term for t in brief.terms] == ["Ember Warden", "ember"]


# ------------------------------------------------------------- plurals

def test_a_plural_longer_term_still_claims_its_span():
    """"Ember Warden" does not match inside "Ember Wardens" — the
    trailing \\b fails against the plural s — so the longer term claimed
    nothing and the nested "Ember" won the span by default. That is the
    exact false positive this resolution exists to prevent, and it
    survived the first fix: a few of them were still in a zh-CN report
    after the singular case was handled."""
    got = applicable_terms("Look. <h>Ember Wardens</h> are powerful.",
                           LOCKED)
    assert got == {"Ember Warden": "守望者"}


def test_several_plural_terms_in_one_line():
    got = applicable_terms(
        "<h>Tide Shards</h> and <h>Ember Wardens</h>.", LOCKED)
    assert got == {"Tide Shard": "潮汐碎片",
                   "Ember Warden": "守望者"}


def test_a_standalone_short_term_survives_a_plural_long_one():
    got = applicable_terms("The ember fled from the Ember Wardens.",
                           LOCKED)
    assert got == {"Ember Warden": "守望者", "ember": "余烬"}


def test_an_es_plural_is_recognised():
    locked = {"Torch": "火把", "Wall Torch": "壁炬"}
    assert applicable_terms("Light the Wall Torches.", locked) == {
        "Wall Torch": "壁炬"}


def test_a_plural_does_not_invent_a_match():
    """The suffix probe only decides COVERAGE for a term already in the
    glossary; it must not make an absent term applicable."""
    assert applicable_terms("The ward stood watch.",
                            {"Warden": "守望者"}) == {}


def test_an_interior_word_may_be_inflected():
    """The glossary holds "Lantern Market"; the script writes
    "Lanterns Market". The inflection is on the FIRST word, so a
    trailing-suffix probe could not see it and the nested "Market"
    claimed the span — several such rows survived two earlier point-fixes
    for trailing plurals."""
    locked = {"Market": "集市", "Lantern Market": "灯笼夜市"}
    assert applicable_terms("We arrived at the Lanterns Market!",
                            locked) == {"Lantern Market": "灯笼夜市"}


def test_the_bare_short_term_still_applies_on_its_own():
    """Suppression must not swallow the short term where it is the only
    thing present."""
    locked = {"Market": "集市", "Lantern Market": "灯笼夜市"}
    assert applicable_terms("A market?", locked) == {"Market": "集市"}


def test_inflection_matching_does_not_invent_terms():
    """The probe decides COVERAGE only; a term absent from the source
    must still match nothing."""
    assert applicable_terms("The ward stood watch.",
                            {"Warden": "守望者"}) == {}
    assert applicable_terms("Markedly quiet tonight.",
                            {"Market": "集市"}) == {}
