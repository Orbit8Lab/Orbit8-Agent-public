"""A job's own locked glossary outranks the glossary remembered from the
client's other jobs of the same game (#166, #125).

The failure: 霜蚀点 was locked as "Frost Node", yet after a new version of
the sources the editor's glossary (v2) said "Frost Point". The new round
carries the job's newest locked version into the staged glossary, and then
merged the glossary memory over it — and the memory held another job of
the same game, approved later with the old rendering. Memory is meant to
fill in what extraction proposes, never to undo this job's own decision.
"""
from __future__ import annotations

import json
from pathlib import Path

from orbit8.controller import Job
from orbit8.glossary_versions import load_latest
from orbit8.schemas import IntakeBrief

from test_drop_apply import advance, send

STRINGS = {"MENU_START": "开始游戏", "TIP_FROST": "霜蚀点会扩散",
           "TIP_01": "按住空格跳跃"}
NEXT = {**STRINGS, "TIP_02": "前往霜蚀点"}                 # one new string


def _job(root: Path, name: str) -> Job:
    src = root / "upload" / f"{name}.json"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(json.dumps(STRINGS, ensure_ascii=False), encoding="utf-8")
    return Job.init(root / "jobs", name, intake=IntakeBrief(
        game="Frost Game", source_lang="zh", target_locales=["en"],
        tenant_id="acme"), source_files=[str(src)])


def _lock_at_g1(job: Job, rendering: str, **more: str) -> None:
    where, _ = advance(job, approve=("G0", "SA"))
    assert where == "G1"
    staged = job.store.stage_dir(3) / "t1.en.staged.json"
    payload = json.loads(staged.read_text(encoding="utf-8"))
    payload["terms"] = {term: {"translation": text, "type": "other",
                               "locked": True}
                        for term, text in {"霜蚀点": rendering, **more}.items()}
    staged.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    job.approve("G1", by="pm")


def test_a_new_round_keeps_the_jobs_own_locked_term(tmp_path):
    job_a = _job(tmp_path, "a")
    _lock_at_g1(job_a, "Frost Node")
    advance(job_a, approve=("G2", "G3", "G4", "G5"))
    # Another job of the same game is approved later with the old rendering:
    # it becomes the client's remembered glossary.
    _lock_at_g1(_job(tmp_path, "b"), "Frost Point", 空格="Space")

    send(job_a, {f"{job_a.job_id}.json": NEXT})
    advance(job_a, approve=("G0", "SA", "G1", "G2", "G3", "G4", "G5"))

    version, terms = load_latest(job_a.store.stage_dir(3), "en")
    assert version == 2
    assert terms["霜蚀点"]["translation"] == "Frost Node"
    # Memory still brings in what this job has not decided.
    assert terms["空格"]["translation"] == "Space"
    assert terms["空格"]["source"].startswith("glossary memory")
