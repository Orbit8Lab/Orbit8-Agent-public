"""A model answer with one string too many, or one missing, no longer
stops production (#18).

The reported failure: a batch of u0090–u0104 came back with u0105 as
well, and the whole step ended with "batch coverage violation".
"""
from __future__ import annotations

import json
import re

import pytest

from orbit8 import agents


class Scripted:
    """Answers each call from a script: a function of the keys asked."""
    name, model, tokens_spent = "s", "t", 0.0

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked = []

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        keys = re.search(r"exactly these keys, once each: (.*)$", user,
                         flags=re.M).group(1).split(", ")
        self.asked.append(keys)
        answer = self.answers.pop(0)(keys)
        return json.dumps({"items": [
            {"key": k, "target_text": f"t-{k}", "term_decisions": {},
             "notes": None} for k in answer]})


ITEMS = [(f"u{i:04d}", f"text {i}") for i in range(90, 105)]


def _translate(provider, items=ITEMS):
    return agents.translate_batch(provider, items, source_lang="zh",
                                  target_lang="en", game="G")[0]


def test_an_extra_key_is_dropped_not_fatal():
    provider = Scripted(lambda keys: keys + ["u0105"])
    result = _translate(provider)
    assert [i.key for i in result.items] == [k for k, _ in ITEMS]
    assert len(provider.asked) == 1


def test_a_repeated_key_is_kept_once():
    provider = Scripted(lambda keys: keys + keys[:2])
    assert len(_translate(provider).items) == len(ITEMS)


def test_missing_keys_are_asked_for_again_once():
    provider = Scripted(lambda keys: keys[:-3], lambda keys: keys)
    result = _translate(provider)
    assert sorted(i.key for i in result.items) == sorted(k for k, _ in ITEMS)
    assert provider.asked[1] == ["u0102", "u0103", "u0104"]


def test_still_missing_after_the_retry_says_so_plainly():
    provider = Scripted(lambda keys: keys[:-1], lambda keys: [])
    with pytest.raises(agents.CoverageError) as err:
        _translate(provider)
    assert "left 1 of 15 strings out" in str(err.value)
    assert "u0104" in str(err.value) and "resume the job" in str(err.value)
    assert len(provider.asked) == 2


def test_repair_keeps_what_came_back():
    provider = Scripted(lambda keys: keys[:1] + ["zzz"])
    flagged = [("a", "src a", "old a", []), ("b", "src b", "old b", [])]
    result, _ = agents.repair_batch(provider, flagged, source_lang="zh",
                                    target_lang="en", game="G")
    assert [i.key for i in result.items] == ["a"]
