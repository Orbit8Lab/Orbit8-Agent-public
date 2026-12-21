"""Read-file for bilingual (LQA) files and glossary imports (#101).

Done when: a two-file fixture (a source export plus a per-locale export)
and an odd termbase layout are read correctly with a scripted provider,
and a wrong pairing is fixed on the retry.
"""
from __future__ import annotations

import csv
from pathlib import Path

import pytest

from orbit8 import pair_reader as pr
from orbit8.codegen import UnsatisfiableInput

SOURCE = [("UI_START", "Start game"), ("UI_QUIT", "Quit"),
          ("UI_SAVE", "Save {0} slots"), ("UI_LOAD", "Load game"),
          ("UI_OPTS", "Options"), ("DLG_HELLO", "Hello, traveller.")]
JA = {"UI_START": "ゲームを始める", "UI_QUIT": "終了する",
      "UI_SAVE": "{0}個のスロットに保存", "UI_LOAD": "ゲームをロード",
      "UI_OPTS": "オプション設定", "DLG_HELLO": "こんにちは、旅人さん。"}


def _csv(path: Path, rows) -> Path:
    with path.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(rows)
    return path


@pytest.fixture()
def two_files(tmp_path):
    src = _csv(tmp_path / "Game_en.csv", [["ID", "English"], *SOURCE])
    # the per-locale export lists the keys in a different order
    keys = [k for k, _ in SOURCE][::-1]
    ja = _csv(tmp_path / "Game_ja.csv",
              [["String ID", "Japanese"], *[[k, JA[k]] for k in keys]])
    return [src, ja]


class Scripted:
    """Answers each call with the next script and records the prompts."""
    name, model, tokens_spent = "scripted", "s", 0.0

    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.prompts = []

    def complete(self, system, user, *, temperature=0.0, max_tokens=3000):
        self.prompts.append(user)
        return self.scripts.pop(0)


JOIN_ON_KEY = '''
import sys
from orbit8_read import sheets, emit
def table(path):
    rows = next(iter(sheets(path).values()))
    return {r[0]: r[1] for r in rows[1:] if r and r[0].strip()}
src, tgt = table(sys.argv[1]), table(sys.argv[2])
emit([{"key": k, "source": v, "target": tgt.get(k, "")} for k, v in src.items()])
'''

JOIN_ON_ROW_ORDER = '''
import sys
from orbit8_read import sheets, emit
a = next(iter(sheets(sys.argv[1]).values()))[1:]
b = next(iter(sheets(sys.argv[2]).values()))[1:]
emit([{"key": x[0], "source": x[1], "target": y[1]} for x, y in zip(a, b)])
'''


def test_a_source_export_and_a_locale_export_are_joined_on_key(two_files):
    provider = Scripted(JOIN_ON_KEY)
    result = pr.read_pairs(provider, two_files, source_lang="en",
                           target_lang="ja")
    pairs = {k: (s, t) for k, s, t, _l in result.output}
    assert pairs["UI_SAVE"] == ("Save {0} slots", "{0}個のスロットに保存")
    assert len(pairs) == 6 and result.report.passed
    assert result.record.attempts == 1
    prompt = provider.prompts[0]
    assert "argv[1]=Game_en.csv" in prompt and "argv[2]=Game_ja.csv" in prompt
    assert "String ID | Japanese" in prompt            # the real profile
    assert "TEMPLATE pairs-two-file-join" in prompt


def test_a_pairing_by_row_order_is_caught_and_fixed_on_the_retry(two_files):
    provider = Scripted(JOIN_ON_ROW_ORDER, JOIN_ON_KEY)
    result = pr.read_pairs(provider, two_files, source_lang="en",
                           target_lang="ja")
    assert result.record.attempts == 2
    retry = provider.prompts[1]
    assert "source and target on the same row" in retry
    assert "Join on the key column" in retry
    assert dict((k, t) for k, _s, t, _l in result.output) == JA


def test_the_source_column_read_twice_is_refused(tmp_path):
    sheet = _csv(tmp_path / "review.csv",
                 [["Key", "English", "Japanese"],
                  *[[k, s, JA[k]] for k, s in SOURCE]])
    twice = ('import sys\nfrom orbit8_read import sheets, emit\n'
             'rows = next(iter(sheets(sys.argv[1]).values()))[1:]\n'
             'emit([{"key": r[0], "source": r[1], "target": r[1]} '
             'for r in rows])\n')
    right = twice.replace('"target": r[1]', '"target": r[2]')
    provider = Scripted(twice, right)
    result = pr.read_pairs(provider, [sheet], source_lang="en",
                           target_lang="ja")
    assert result.record.attempts == 2
    assert "target is not the source" in provider.prompts[1]
    assert "read twice" in provider.prompts[1]


def test_one_language_only_stops_at_once(tmp_path):
    only = _csv(tmp_path / "Game_ja.csv", [["ID", "Japanese"],
                                           *[[k, v] for k, v in JA.items()]])
    script = ('import sys\nfrom orbit8_read import sheets, emit\n'
              'rows = next(iter(sheets(sys.argv[1]).values()))[1:]\n'
              'emit([{"key": r[0], "source": r[1], "target": ""} '
              'for r in rows])\n')
    provider = Scripted(script, script, script)
    with pytest.raises(UnsatisfiableInput):
        pr.read_pairs(provider, [only], source_lang="en", target_lang="ja")
    assert len(provider.prompts) == 1


def test_a_stored_script_is_reused_without_a_model_while_it_passes(two_files):
    result = pr.read_pairs(None, two_files, source_lang="en",
                           target_lang="ja", start_from=JOIN_ON_KEY)
    assert result.record.attempts == 0 and len(result.output) == 6
    with pytest.raises(pr.ReadFailed) as err:
        pr.read_pairs(None, two_files, source_lang="en", target_lang="ja",
                      start_from=JOIN_ON_ROW_ORDER)
    assert "same row" in str(err.value)
    provider = Scripted(JOIN_ON_KEY)
    revised = pr.read_pairs(provider, two_files, source_lang="en",
                            target_lang="ja", start_from=JOIN_ON_ROW_ORDER)
    assert revised.record.attempts == 1
    assert "YOUR PREVIOUS SCRIPT" in provider.prompts[0]


# ------------------------------------------------------ glossary reviews

TERMBASE = [
    ["Terminology review — locked 2026-11-01", "", "", ""],
    ["Reviewer notes: keep=N rows are dropped", "", "", ""],
    ["", "", "", ""],
    ["No.", "EN Term", "JA (final)", "Keep?"],
    ["1", "Barrier", "バリア", "Y"],
    ["2", "Tide Trial", "潮の試練", "Y"],
    ["3", "Ember Shard", "残り火のかけら", "N"],
    ["4", "Guild Hall", "ギルドホール", "Y"],
]

REVIEW_SCRIPT = '''
import sys
from orbit8_read import sheets, find_header, emit
table = next(iter(sheets(sys.argv[1]).values()))
header, cols = find_header(table, "EN Term", "JA (final)", "Keep?")
t, f, k = cols["en term"], cols["ja (final)"], cols["keep?"]
emit([{"term": r[t], "final": r[f], "keep": r[k]}
      for r in table[header + 1:LIMIT] if r[t].strip()])
'''


def test_an_odd_termbase_layout_is_read_and_a_short_read_retried(tmp_path):
    sheet = _csv(tmp_path / "terms.csv", TERMBASE)
    short = REVIEW_SCRIPT.replace("LIMIT", "header + 3")
    whole = REVIEW_SCRIPT.replace("LIMIT", "")
    provider = Scripted(short, whole)
    result = pr.read_review_rows(provider, sheet, source_lang="en",
                                 target_lang="ja")
    assert result.record.attempts == 2
    assert "every term row read" in provider.prompts[1]
    assert [r.term for r in result.output] == ["Barrier", "Tide Trial",
                                               "Ember Shard", "Guild Hall"]
    assert result.output[2].keep == "N" and result.output[0].final == "バリア"


def test_glossary_import_uses_the_checked_reader(tmp_path):
    from orbit8.glossary_import import import_review_files, merge_review
    sheet = _csv(tmp_path / "terms.csv", TERMBASE)
    stored = {}

    class Cache:
        def get(self, key):
            return stored.get(key)

        def put(self, key, record, fingerprint):
            stored[key] = record.script

    provider = Scripted(REVIEW_SCRIPT.replace("LIMIT", ""))
    rows, records = import_review_files(provider, [sheet], adapter_cache=Cache(),
                                        source_lang="en", target_lang="ja")
    terms, report = merge_review(rows)
    assert set(terms) == {"Barrier", "Tide Trial", "Guild Hall"}
    assert report.dropped_keep_n == 1 and len(records) == 1
    # the second import reuses the stored script: no model call
    again, records = import_review_files(Scripted(), [sheet],
                                         adapter_cache=Cache(),
                                         source_lang="en", target_lang="ja")
    assert len(again) == 4 and records == []
