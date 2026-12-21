"""#139, generalised: every structured AI call gets output room for what
its answer must hold. A fixed cap ran out on a long batch, a job with many
languages or a long store description; the cut-off answer failed
validation, and the repair dropped fields to fit."""
from __future__ import annotations

import json

from orbit8 import agents
from orbit8.agents import MAX_OUTPUT, est_tokens, translation_budget
from orbit8.schemas import (BugType, Finding, IntakeBrief, Severity,
                            StyleBrief)

LONG_ZH = "传说之剑在黑夜中发光，" * 30          # ~300 CJK characters
LONG_EN = "The legendary sword glows in the night. " * 20


class Recorder:
    """Answers with a fixed reply and records the room each call had."""
    name, model = "rec", "t"

    def __init__(self, reply):
        self.reply = reply
        self.budgets = []
        self.tokens_spent = 0.0

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        self.budgets.append(max_tokens)
        reply = self.reply(user) if callable(self.reply) else self.reply
        return json.dumps(reply, ensure_ascii=False)


def _items(keys):
    return {"items": [{"key": k, "target_text": "x"} for k in keys]}


def test_token_estimates_are_generous_for_cjk():
    assert est_tokens("传说之剑") == 5 and est_tokens("") == 1
    assert est_tokens("Hello world") == 4


def test_a_batch_of_long_strings_gets_room_for_each_translation():
    short = [("k1", "开始"), ("k2", "退出")]
    long_ = [(f"k{i}", LONG_ZH) for i in range(10)]
    assert translation_budget(t for _, t in short) == 200 * 2 + 500  # floor
    need = translation_budget(t for _, t in long_)
    assert need >= 10 * 2 * 300 and need > 200 * 10 + 500
    rec = Recorder(_items([k for k, _ in long_]))
    agents.translate_batch(rec, long_, source_lang="zh", target_lang="en",
                           game="G")
    assert rec.budgets == [need]


def test_the_cap_holds():
    huge = [LONG_ZH * 5] * 40
    assert translation_budget(huge) == MAX_OUTPUT


def test_repair_and_review_size_by_the_translations():
    finding = Finding(key="k", bug_type=BugType.TERMINOLOGY,
                      severity=Severity.HIGH, message="m",
                      evidence="")
    rec = Recorder(_items(["k"]))
    agents.repair_batch(rec, [("k", "源", LONG_EN, [finding])],
                        source_lang="zh", target_lang="en", game="G")
    assert rec.budgets[0] > 200 + 500
    rec = Recorder({"findings": []})
    agents.review_batch(rec, [("k", "源", LONG_EN)] * 5, source_lang="zh",
                        target_lang="en", game="G")
    assert rec.budgets[0] >= 800 + 5 * (300 + 2 * est_tokens(LONG_EN))


def test_classification_room_grows_with_long_keys():
    keys = [f"UI/Menus/Settings/Graphics/Advanced/Option_{i:04d}_Label"
            for i in range(40)]
    rec = Recorder({"items": [{"key": k, "domain": "ui"} for k in keys]})
    agents.classify_domains(rec, [(k, "设置") for k in keys])
    assert rec.budgets[0] > 40 * 40 + 200


def test_many_languages_get_room_for_a_note_each():
    locales = [f"l{i}" for i in range(12)]
    rec = Recorder({"per_locale_notes": {}})
    agents.analyze_style(rec, ["a"], game="G", source_lang="en",
                         target_locales=locales)
    assert rec.budgets[0] == 1000 + 200 * 12
    rec = Recorder({"assessments": [], "summary": "s"})
    agents.analyze_market(rec, IntakeBrief(game="G", source_lang="en",
                                           target_locales=locales))
    assert rec.budgets[0] == 800 + 350 * 12


def test_store_copy_in_chinese_gets_room_for_its_character_limits():
    def kit(user):
        return {"game": "G", "target_locale": "zh", "key_messages": [],
                "store_copy": []}
    rec = Recorder(kit)
    intake = IntakeBrief(game="G", source_lang="en", target_locales=["zh"],
                         platforms=["steam", "epic"])
    agents.write_marketing(rec, intake=intake, target_locale="zh")
    assert rec.budgets[0] == min(MAX_OUTPUT, 2000 + 300 + 8000 + 250 + 4000)
    rec = Recorder(kit)
    agents.write_marketing(rec, intake=intake, target_locale="de")
    assert rec.budgets[0] == 2000 + int(0.4 * (300 + 8000 + 250 + 4000))
    rec = Recorder(kit)
    agents.write_marketing(rec, intake=IntakeBrief(
        game="G", source_lang="en", target_locales=["de"],
        platforms=["googleplay"]), target_locale="de")
    assert rec.budgets[0] == 6000                      # floor holds


def test_a_verdict_can_rewrite_a_long_target():
    rec = Recorder({"decision": "confirm", "confidence": 0.9,
                    "reasoning": "r"})
    finding = Finding(key="k", bug_type=BugType.GRAMMAR,
                      severity=Severity.LOW, message="m",
                      evidence="")
    agents.verify_finding(rec, key="k", source="源", target=LONG_EN * 3,
                          finding=finding, source_lang="zh",
                          target_lang="en", game="G",
                          style_brief=StyleBrief())
    assert rec.budgets[0] > 600


def test_post_editing_suggestions_fit_a_long_segment():
    from orbit8.pe import ai
    rec = Recorder({"suggestions": []})
    user = (f"**SOURCE (zh):**\n{LONG_ZH}\n\n**MACHINE TRANSLATION:**\nx\n\n"
            f"**CURRENT TRANSLATION (en):**\n{LONG_EN}")
    ai.ask(rec, user)
    assert rec.budgets[0] >= 600 + 3 * (100 + 2 * est_tokens(LONG_ZH))
    rec = Recorder({"suggestions": []})
    ai.ask(rec, "**SOURCE (zh):**\n开始\n\n**CURRENT TRANSLATION (en):**\nStart")
    assert rec.budgets[0] == 1200


def test_term_judging_gets_room_for_a_rendering_per_language():
    def cands(term):
        return [{"i": i, "term": term, "freq": 3, "alone": 1}
                for i in range(40)]
    locales = ["en", "ja", "ko", "de", "fr"]

    def judge(candidates):
        rec = Recorder({"terms": [{"i": c["i"], "keep": False}
                                  for c in candidates]})
        agents.judge_terms(rec, candidates, game="G", source_lang="zh",
                           target_locales=locales)
        return rec.budgets[0]

    short, long_ = judge(cands("剑")), judge(cands("传说之剑与黑夜守护者之盾"))
    assert short >= 800 + 40 * (40 + 5 * 20)
    assert long_ > short
    assert judge(cands(LONG_ZH)) == MAX_OUTPUT
