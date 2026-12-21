"""#167: similar strings meet — in the translator's prompt, the G1 review
and the editor's TM panel.

- each translation batch is shown the earlier translations most like it,
  not the first rows of the TM;
- a glossary term stored in the plural matches the singular, and back;
- a client file's pair under the same key with an older source is where
  the translator starts (never reused as is);
- punctuation and quote style do not hide a TM match;
- related glossary terms sit together in the G1 review.
"""
from __future__ import annotations

import json
import re

import pytest

from orbit8.gate_checks import GateConfig, applicable_terms, glossary_breaks
from orbit8.glossary_table import Row, group_similar
from orbit8.graphs.translate import (StageContext, TranslateConfig,
                                     run_translate_stage)
from orbit8.memory import RunDB, TranslationMemory
from orbit8.pe.tm import Index, score, suggest
from orbit8.schemas import Domain, UniqueString
from orbit8.tm_files import normalize

LOC = "zh-CN"


class Capture:
    """A provider that records prompts and answers every item."""
    name, model, tokens_spent = "cap", "cap", 0.0

    def __init__(self):
        self.prompts = []

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        self.prompts.append(user)
        keys = re.findall(r"^### (\S+)$", user, flags=re.M)
        return json.dumps({"items": [
            {"key": k, "target_text": "译文", "term_decisions": {},
             "notes": None} for k in keys if k != "END"]}, ensure_ascii=False)


def _translate(tmp_path, strings, tm_pairs=(), previous=None):
    db = RunDB(tmp_path / "run.db")
    db.seed([UniqueString(uid=uid, text=text, keys=[uid])
             for uid, text in strings])
    for uid, _ in strings:
        db.label(uid, Domain.UI)
    for uid, (old_target, old_text) in (previous or {}).items():
        db.set_previous(uid, old_target, "client-file", old_text)
    tm = TranslationMemory(tmp_path / "tm.db")
    for source, target, kw in tm_pairs:
        tm.store(source, target, LOC, **kw)
    provider = Capture()
    run_translate_stage(StageContext(provider=provider, cfg=TranslateConfig(
        game="G", source_lang="en", locale=LOC, critic_mode="off",
        dry_run=True, gate=GateConfig(source_lang="en", target_lang=LOC)),
        run_db=db, tm=tm), "j")
    return "\n".join(provider.prompts)


# ------------------------------------------------- examples per batch

def test_the_translator_sees_similar_translations_not_arbitrary_rows(tmp_path):
    prompt = _translate(tmp_path, [("u1", "You found 3 Mana Potions.")],
                        tm_pairs=[
        ("Talk to the Guild master.", "和行会会长谈谈。", {"origin": "client"}),
        ("Start Game", "开始游戏", {"origin": "client"}),
        ("You found a Mana Potion.", "你找到了一瓶法力药水。",
         {"origin": "client"})])
    assert "You found a Mana Potion." in prompt
    assert "Talk to the Guild master." not in prompt
    assert "Start Game" not in prompt


def test_nothing_similar_means_no_examples(tmp_path):
    prompt = _translate(tmp_path, [("u1", "Open the map")], tm_pairs=[
        ("Talk to the Guild master.", "和行会会长谈谈。", {"origin": "client"})])
    assert "SIMILAR EARLIER TRANSLATIONS" not in prompt


def test_reference_and_refused_pairs_are_never_examples(tmp_path):
    tm = TranslationMemory(tmp_path / "tm.db")
    tm.store("Open the gate", "打开大门", LOC, origin="client",
             trust="reference")
    tm.store("Open the gates", "打开城门", LOC, origin="client",
             trust="reuse", clash=True)
    tm.store("Open the door", "开门", LOC, origin="client", trust="reuse")
    assert tm.similar(LOC, ["Open the doors"]) == [("Open the door", "开门")]
    # a new pair is seen without reopening the memory
    tm.store("Open the doors now", "现在开门", LOC, origin="machine")
    assert ("Open the doors now", "现在开门") in tm.similar(
        LOC, ["Open the doors"])


# ------------------------------------------------------ plural terms

def test_a_term_stored_in_the_plural_matches_the_singular():
    terms = {"Ember Coins": "余烬币"}
    assert applicable_terms("You earned 1 Ember Coin.", terms)
    assert applicable_terms("You earned 5 Ember Coins.", terms)
    assert applicable_terms("Open 2 Loot Boxes", {"Loot Box": "宝箱"})
    assert applicable_terms("Open the Loot Box", {"Loot Boxes": "宝箱"})
    assert applicable_terms("A glass of water", {"Glasses": "玻璃杯"})
    assert not applicable_terms("Talk to Bo", {"Boss": "首领"})   # not -ss
    assert not applicable_terms("Coinage", {"Coins": "硬币"})
    assert applicable_terms("Light a match", {"Matches": "火柴"})
    assert applicable_terms("Board the bus", {"Buses": "巴士"})
    assert applicable_terms("Read the note", {"Notes": "笔记"})
    cfg = GateConfig(source_lang="en", target_lang=LOC,
                     locked_terms=terms)
    assert glossary_breaks("You earned 1 Ember Coin.", "你获得了1枚金币。",
                           cfg) == ["Ember Coins"]


@pytest.mark.parametrize("term, unrelated", [
    ("Notes", "Do not enter"),          # "-es" is not stripped after "t"
    ("Modes", "Install the mod"),
    ("Planes", "Make a plan"),
    ("Ores", "This or that"),
    ("Bonus", "Talk to Bonu"),          # "-us" is not a plural
    ("Axis", "Axi"),
])
def test_a_plural_term_does_not_claim_unrelated_words(term, unrelated):
    assert applicable_terms(unrelated, {term: "X"}) == {}
    cfg = GateConfig(source_lang="en", target_lang=LOC,
                     locked_terms={term: "X"})
    assert glossary_breaks(unrelated, "无关译文", cfg) == []


def test_a_term_split_by_a_non_breaking_or_double_space_is_found():
    terms = {"Mana Potion": "法力药水"}
    assert applicable_terms("Drink a Mana Potion.", terms)
    assert applicable_terms("Drink a Mana  Potion.", terms)


# --------------------------------------------------- changed key

def test_an_older_source_under_the_same_key_is_the_starting_point(tmp_path):
    prompt = _translate(tmp_path, [("u1", "Save your progress now")],
                        previous={"u1": ("保存你的进度", "Save your progress")})
    assert "REVISED STRINGS" in prompt
    assert "保存你的进度" in prompt


# ------------------------------------------------------- TM panel

def test_punctuation_and_quote_style_do_not_hide_a_match():
    assert score("Game saved", "Game saved.") == 93   # was 67, hidden
    assert score("Don’t go there", "Don't go there") == 99
    assert score("Game saved", "Game loaded") < 70
    index = Index([{"source": "Game saved.", "target": "游戏已保存。",
                   "origin": "human"}])
    found = suggest("Game saved", mt_target="", indexes=[index])
    assert [f["target"] for f in found] == ["游戏已保存。"]
    assert normalize("Don’t  stop {name}") == normalize("don't stop {0}")


# ---------------------------------------------------- G1 review order

def test_related_terms_sit_together_in_the_review():
    terms = ["Bat", "Mana Potion", "Rift", "Large Mana Potions", "合成",
             "Mana", "合成台", "Dragon Slayer", "Dragon", "Glass", "Glasses"]
    ordered = [r.term for r in group_similar([Row(term=t) for t in terms])]
    assert ordered == ["Bat", "Mana Potion", "Large Mana Potions", "Mana",
                       "Rift", "合成", "合成台", "Dragon Slayer", "Dragon",
                       "Glass", "Glasses"]
