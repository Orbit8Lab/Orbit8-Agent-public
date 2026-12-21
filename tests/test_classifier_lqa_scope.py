"""#38: classification must not leave most strings on the fallback label,
and LQA must review every translated string — including the ones a
low-confidence label sent to MTPE.

Live case: a job of about 540 strings had every one labelled "ui, 0.5"
(the .po keys matched no key-prefix rule, and the AI classifier was off),
so over 90% went to MTPE and LQA checked only the few dozen glossary
prefills."""
from __future__ import annotations

import json
import re

import pytest

from orbit8.gate_checks import GateConfig
from orbit8.graphs.context import (ClassificationFailed, ContextConfig,
                                   classify_uniques, run_context_stage)
from orbit8.graphs.lqa import LQAConfig, LQAContext, run_lqa_stage
from orbit8.memory import RunDB
from orbit8.schemas import Domain, UniqueString


class Classifier:
    """Answers every classification batch with one domain, recording calls."""
    name, model, tokens_spent = "scripted", "test", 0.0

    def __init__(self, domain="dialogue", fail=False):
        self.domain, self.fail, self.calls = domain, fail, 0

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        if "domain label" not in system:          # the style analyst
            return json.dumps({"genre": ["rpg"], "sample_size": 1,
                               "per_locale_notes": {"en": ""}})
        self.calls += 1
        if self.fail:
            raise RuntimeError("provider down")
        keys = re.search(r"exactly these keys, once each: (.*)$", user,
                         re.S).group(1).strip().split(", ")
        return json.dumps({"items": [{"key": k, "domain": self.domain,
                                      "confidence": 0.9} for k in keys]})


def _uniques(n=25, key=lambda i: f"9F3A{i:04X}B2C1", context=None):
    """Opaque UE-style keys: no key-prefix rule matches them."""
    return [UniqueString(uid=f"u{i:04d}", text=f"Line number {i}, friend.",
                         keys=[key(i)], context=context) for i in range(n)]


def test_rules_first_then_ai_for_the_leftovers():
    uniques = _uniques(3) + [UniqueString(uid="u9000", text="Start",
                                          keys=["UI_START"])]
    provider = Classifier("dialogue")
    labels, fingerprint = classify_uniques(uniques, provider=provider)
    by_uid = {i.key: i for i in labels.items}
    assert by_uid["u9000"].source == "key_rule"
    assert by_uid["u9000"].domain == Domain.UI
    assert {by_uid[f"u{i:04d}"].source for i in range(3)} == {"llm"}
    assert by_uid["u0000"].domain == Domain.DIALOGUE
    assert by_uid["u0000"].confidence >= 0.6     # above the MTPE threshold
    assert provider.calls == 1 and fingerprint


def test_engine_location_beats_the_fallback_without_any_model():
    uniques = _uniques(2, context="#: /Game/Dialogue/Act1/NPC_Greeting")
    labels, fingerprint = classify_uniques(uniques, provider=None)
    assert {(i.domain, i.source) for i in labels.items} == {
        (Domain.DIALOGUE, "location")}
    assert fingerprint is None


def test_context_fails_loudly_when_most_strings_stay_unclassified(tmp_path):
    db = RunDB(tmp_path / "en.db")
    uniques = _uniques(25)
    db.seed(uniques)
    cfg = ContextConfig(game="G", source_lang="zh", target_locales=["en"])
    with pytest.raises(ClassificationFailed, match="100% of 25 strings"):
        run_context_stage(Classifier(fail=True), cfg, uniques, db)


def test_context_live_run_labels_opaque_keys_with_the_ai(tmp_path):
    db = RunDB(tmp_path / "en.db")
    uniques = _uniques(25)
    db.seed(uniques)
    cfg = ContextConfig(game="G", source_lang="zh", target_locales=["en"])
    _brief, labels, fps = run_context_stage(Classifier("item_desc"), cfg,
                                            uniques, db)
    assert fps["classify"]
    assert {i.source for i in labels.items} == {"llm"}
    assert db.get("u0000")["domain"] == "item_desc"


def test_dry_run_stays_rules_only(tmp_path):
    db = RunDB(tmp_path / "en.db")
    uniques = _uniques(25)
    db.seed(uniques)
    cfg = ContextConfig(game="G", source_lang="zh", target_locales=["en"],
                        dry_run=True)
    _brief, labels, fps = run_context_stage(Classifier(), cfg, uniques, db)
    assert fps["classify"] is None
    assert {i.source for i in labels.items} == {"fallback"}


# ---------------------------------------------------------------- LQA scope

def _lqa_db(tmp_path):
    db = RunDB(tmp_path / "zh.db")
    db.seed([UniqueString(uid="a", text="Deal {0} damage", keys=["K_A"]),
             UniqueString(uid="m", text="Gain {0} gold", keys=["K_M"]),
             UniqueString(uid="p", text="Open the gate", keys=["K_P"])])
    db.record("a", status="accepted", target="造成{0}点伤害",
              resolution="prefill")
    # Routed to MTPE by a low-confidence label, with a placeholder bug.
    db.record("m", status="mtpe", target="获得金币",
              resolution="low_confidence")
    db.record("p", status="pending")              # never translated
    return db


def _run(db, **cfg):
    config = LQAConfig(game="G", source_lang="en", locale="zh",
                       deterministic_only=True,
                       gate=GateConfig(source_lang="en", target_lang="zh"),
                       **cfg)
    return run_lqa_stage(LQAContext(provider=None, cfg=config, run_db=db),
                         "job")


def test_lqa_reviews_mtpe_strings_and_states_coverage(tmp_path):
    db = _lqa_db(tmp_path)
    report = _run(db)
    assert report.checked == 2 and report.segments_total == 2
    assert report.scope == ["accepted", "mtpe"]
    assert [i.uid for i in report.items] == ["m"]          # placeholder lost
    row = db.get("m")
    assert row["status"] == "mtpe"                         # still in the queue
    assert row["findings"]                                  # for its editor


def test_lqa_can_be_limited_to_some_strings(tmp_path):
    db = _lqa_db(tmp_path)
    report = _run(db, uids=frozenset({"a"}))
    assert report.checked == 1 and report.items == []
