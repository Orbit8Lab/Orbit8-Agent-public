"""Grouping wired through ingest → run DB → the two stages.

The unit tests in test_grouping.py prove the planners are correct. These
prove the pipeline actually USES them — a correct planner nothing calls
is worth nothing, and that gap would not show up as a failure anywhere.
"""
from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path

from orbit8.ingest import dedup, run_ingest
from orbit8.memory import RunDB
from orbit8.schemas import (STORY_DOMAINS, STORY_DOMAIN_VALUES, Domain,
                            UniqueString)


def _tmpdb() -> Path:
    return Path(tempfile.mkdtemp()) / "run.db"


# ---------------------------------------------------------------- ingest

def test_dedup_carries_the_conversation_through():
    from orbit8.schemas import SourceString
    recs = [SourceString(key="dlg.ch01.s03.001", text="你好"),
            SourceString(key="dlg.ch01.s03.002", text="再见")]
    uniques = {u.text: u for u in dedup(recs)}
    assert uniques["你好"].group_id == "dlg.ch01.s03"
    assert uniques["你好"].seq == 1
    assert uniques["再见"].seq == 2


def test_a_repeated_line_keeps_its_first_position():
    """`是。` appears in two scenes. Dedup translates it once — correct for
    cost and for consistency — and it keeps the position of the exchange
    it first opens rather than drifting to the last one seen."""
    from orbit8.schemas import SourceString
    recs = [SourceString(key="dlg.s03.007", text="是。"),
            SourceString(key="dlg.s04.001", text="是。")]
    unique = dedup(recs)[0]
    assert unique.group_id == "dlg.s03" and unique.seq == 7
    assert unique.keys == ["dlg.s03.007", "dlg.s04.001"]


def test_ingest_reports_what_grouping_achieved(tmp_path: Path):
    import json
    src = tmp_path / "s.json"
    src.write_text(json.dumps({
        "dlg.s1.001": "一", "dlg.s1.002": "二", "ui.ok": "确定"}),
        encoding="utf-8")
    _records, _uniques, report = run_ingest([src])
    assert report.grouping["grouped_keys"] == 2
    assert report.grouping["groups"] >= 1


# ---------------------------------------------------------------- run DB

def test_run_db_round_trips_the_group():
    db = RunDB(_tmpdb())
    db.seed([UniqueString(uid="u0", text="你好", keys=["dlg.s1.001"],
                          group_id="dlg.s1", seq=1)])
    assert db.get("u0")["group_id"] == "dlg.s1"
    assert db.by_status("pending")[0]["seq"] == 1
    ref = db.refs("pending")[0]
    assert ref.group_id == "dlg.s1" and ref.seq == 1


def test_a_pre_grouping_job_migrates_without_losing_work():
    """Dropping the DB to gain grouping would throw away every
    translation already accepted in it."""
    path = _tmpdb()
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE segments (
        uid TEXT PRIMARY KEY, text TEXT NOT NULL, keys_json TEXT NOT NULL,
        context TEXT, domain TEXT NOT NULL DEFAULT 'ui',
        confidence REAL NOT NULL DEFAULT 1.0,
        status TEXT NOT NULL DEFAULT 'pending', target TEXT,
        resolution TEXT, findings_json TEXT NOT NULL DEFAULT '[]')""")
    conn.execute("INSERT INTO segments (uid, text, keys_json, status, target) "
                 "VALUES ('u0', '旧', '[\"k\"]', 'accepted', 'old')")
    conn.commit()
    conn.close()

    row = RunDB(path).get("u0")
    assert row["target"] == "old"          # the work survived
    assert row["group_id"] is None         # it just batches the old way


# ----------------------------------------------------------- the stages

def test_story_domains_have_one_definition():
    """Translate and LQA both split on this; two copies would drift the
    moment a domain is added."""
    assert STORY_DOMAINS == {Domain.DIALOGUE, Domain.MARKETING}
    assert STORY_DOMAIN_VALUES == {"dialogue", "marketing"}


def test_translate_stage_uses_conversation_and_family_batching():
    import inspect

    from orbit8.graphs import translate
    assert "plan_translate_batches" in inspect.getsource(
        translate.run_translate_stage)
    planner = inspect.getsource(translate.plan_translate_batches)
    assert "plan_story_batches" in planner and "STORY_DOMAINS" in planner
    assert "plan_similarity_batches" in planner


def test_lqa_uses_both_axes():
    import inspect

    from orbit8.graphs import lqa
    source = inspect.getsource(lqa.build_lqa_graph)
    assert "plan_story_batches" in source, "story is not conversation-batched"
    assert "plan_similarity_batches" in source, "strings are not clustered"


def test_translate_only_claims_a_conversation_when_it_has_one():
    """A lone leftover line framed as 'consecutive lines of one
    conversation' is a lie the model will try to honour."""
    import inspect

    from orbit8.graphs import translate
    source = inspect.getsource(translate.build_translate_graph)
    assert "len(groups) == 1" in source
    assert "len(items) > 1" in source


def test_the_conversation_prompt_is_opt_in():
    """Default off: UI batches are not exchanges, and telling the model
    they are would invent continuity that is not there."""
    import inspect

    from orbit8 import agents
    sig = inspect.signature(agents.translate_batch)
    assert sig.parameters["conversation"].default is False


# ------------------------------------- similar strings share a translate call

UI = {  # uid -> text, deliberately interleaved so a slice would split them
    "u01": "+10 HP", "u02": "Open the door.", "u03": "Settings",
    "u04": "+20 HP", "u05": "Quit", "u06": "Open the Door!",
    "u07": "+35 HP", "u08": "Credits", "u09": "open the door",
    "u10": "Save {0} items", "u11": "Options", "u12": "Save {1} items",
}


def _cfg(**kw):
    from orbit8.graphs.translate import TranslateConfig
    return TranslateConfig(game="G", source_lang="en", locale="zh",
                           critic_mode="off", dry_run=True, **kw)


def test_ui_batches_keep_template_families_together_and_adjacent():
    from orbit8.graphs.translate import plan_translate_batches
    segments = [{"uid": u, "domain": "ui", "group_id": None, "seq": None}
                for u in UI]
    batches = plan_translate_batches(Domain.UI, segments, text_of=UI.get,
                                     cfg=_cfg(batch_size=4))
    flat = [seg for batch in batches for seg in batch]
    # Identity: every segment exactly once, the very same dicts, ids only.
    assert sorted(seg["uid"] for seg in flat) == sorted(UI)
    assert all(any(seg is orig for orig in segments) for seg in flat)
    assert all("text" not in seg for seg in flat)
    assert all(len(b) <= 4 for b in batches)
    for family in (["u01", "u04", "u07"], ["u02", "u06", "u09"],
                   ["u10", "u12"]):
        homes = [i for i, b in enumerate(batches)
                 for seg in b if seg["uid"] in family]
        assert len(set(homes)) == 1, f"{family} split across calls"
        uids = [seg["uid"] for seg in batches[homes[0]]]
        positions = sorted(uids.index(u) for u in family)
        assert positions == list(range(positions[0],
                                       positions[0] + len(family)))


def test_story_batches_are_still_conversations():
    from orbit8.graphs.translate import plan_translate_batches
    segments = [{"uid": f"d{i}", "domain": "dialogue", "group_id": "s1",
                 "seq": i} for i in range(3)]
    batches = plan_translate_batches(
        Domain.DIALOGUE, segments, text_of=lambda u: "+10 HP",
        cfg=_cfg())
    assert [[s["uid"] for s in b] for b in batches] == [["d0", "d1", "d2"]]


def test_family_batching_writes_every_translation_to_its_own_string(tmp_path):
    """End to end on the dry-run provider: each string comes back with ITS
    OWN rendering, and every game key still maps to its string."""
    from orbit8.graphs.translate import StageContext, run_translate_stage
    from orbit8.llm import EchoProvider
    run_db = RunDB(tmp_path / "zh.db")
    run_db.seed([UniqueString(uid=u, text=t, keys=[f"KEY_{u}", f"ALT_{u}"])
                 for u, t in UI.items()])
    ctx = StageContext(provider=EchoProvider("zh"), cfg=_cfg(batch_size=4),
                       run_db=run_db)
    run_translate_stage(ctx, "job-1")
    for uid, text in UI.items():
        row = run_db.get(uid)
        assert row["keys"] == [f"KEY_{uid}", f"ALT_{uid}"]
        assert row["target"] and text in row["target"], (uid, row["target"])
    # ... and the delivered file fans each string back out to ITS keys.
    import json as _json

    from orbit8.graphs.stages import emit_translations
    for uid in UI:                       # approve whatever went to MTPE
        if run_db.get(uid)["status"] != "accepted":
            run_db.record(uid, status="accepted")
    out = tmp_path / "zh.jsonl"
    assert emit_translations(run_db, out, source_lang="en",
                             locale="zh") == 2 * len(UI)
    lines = [_json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
    by_key = {l["key"]: l for l in lines}
    assert sorted(by_key) == sorted(k for u in UI for k in (f"KEY_{u}", f"ALT_{u}"))
    for uid, text in UI.items():
        for key in (f"KEY_{uid}", f"ALT_{uid}"):
            assert by_key[key]["source_text"] == text
            assert by_key[key]["target_text"] == run_db.get(uid)["target"]
