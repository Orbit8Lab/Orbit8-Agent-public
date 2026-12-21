"""Issue #25: a game name holding "/" ("TaleofAshes 2 01/01/2026") crashed
the LQA deliverable — once in the Excel sheet title, and again in the
filename, where "/" became folders that did not exist."""
from __future__ import annotations

import json
from pathlib import Path

import openpyxl
import pytest

from orbit8.bug_report import (SHEET_TITLE_MAX, deliverable_slug,
                               safe_filename_part, sheet_title,
                               write_bug_report_xlsx)
from orbit8.controller import Job
from orbit8.external_lqa import run_external_lqa
from orbit8.llm import EchoProvider
from orbit8.orchestrator import ChatOrchestrator
from orbit8.schemas import IntakeBrief, LQAReport

GAME = "TaleofAshes 2 01/01/2026"
EXCEL_FORBIDDEN = set('/\\?*[]:')


# ------------------------------------------------------------- helpers

@pytest.mark.parametrize("game,locale", [
    (GAME, "zh"),
    ("A:B [beta] *test*? \\x/", "zh-CN"),
    ("一个非常非常非常非常非常非常非常非常长的游戏名字 Deluxe Edition", "ja"),
    ("'quoted'", "ko"),
    ("", "en"),
])
def test_sheet_title_is_always_legal(game, locale):
    title = sheet_title(game, locale)
    assert 0 < len(title) <= SHEET_TITLE_MAX
    assert not EXCEL_FORBIDDEN & set(title)
    assert not title.startswith("'") and not title.endswith("'")
    assert title.endswith(f"LQA {locale}")      # locale never truncated away
    # openpyxl is the judge: it raises on an illegal title
    openpyxl.Workbook().active.title = title


def test_sheet_title_unchanged_for_plain_names():
    assert sheet_title("Hollowbrook", "ja") == "Hollowbrook LQA ja"


@pytest.mark.parametrize("game,slug", [
    ("Hollowbrook", "Hollowbrook"),                        # unchanged: existing files
    ("Tale of Ashes", "TaleofAshes"),            # keep their names
    (GAME, "TaleofAshes201-01-2026"),
    ("Game: A/B <v2>?", "Game-A-B-v2"),
    ("灰烬物语", "灰烬物语"),
    ("///", "Game"),
])
def test_deliverable_slug(game, slug):
    assert deliverable_slug(game) == slug
    assert "/" not in slug and "\\" not in slug


def test_safe_filename_part_drops_traversal():
    assert "/" not in safe_filename_part("../../etc")
    assert safe_filename_part("") == ""


def test_writer_accepts_the_reported_game_name(tmp_path: Path):
    report = LQAReport(job_id="j", locale="zh", checked=0,
                       flagged_strings=0, findings_total=0, confirmed=0,
                       overturned=0, uncertain=0, block_ship=False)
    path = tmp_path / f"{deliverable_slug(GAME)}_Bug_Report_zh.xlsx"
    write_bug_report_xlsx(report, path, suggestions={}, game=GAME)
    assert path.exists()
    assert openpyxl.load_workbook(path).active.title == sheet_title(GAME,
                                                                     "zh")


# ------------------------------------------------- the chat tool, end to end

def test_lqa_report_tool_with_slash_in_game_name(tmp_path: Path):
    """The exact failure from the web assistant: building the zh report
    for a job whose game name carries a date."""
    intake = IntakeBrief(game=GAME, source_lang="en", target_locales=["zh"])
    job = Job.init(tmp_path / "proj" / "jobs", "j", intake=intake,
                   source_files=[])
    chat = ChatOrchestrator(job, EchoProvider("zh"), operator="t",
                            dry_run=True)
    pairs = tmp_path / "proj" / "zh.jsonl"
    pairs.write_text(json.dumps(
        {"key": "a", "source_language": "en", "target_language": "zh",
         "source_text": "Start Game", "target_text": "开始游戏"},
        ensure_ascii=False) + "\n", encoding="utf-8")
    run_external_lqa(job, None, pairs, name="zh", deterministic_only=True)

    out = json.loads(chat._t_lqa_report({"name": "zh", "no_suggestions": True,
                                         "tag": "v1/final"}))
    assert out["status"] == "complete", out
    xlsx = Path(out["xlsx"])
    assert xlsx.exists()
    assert xlsx.name == "TaleofAshes201-01-2026_Bug_Report_zh.v1-final.xlsx"
    # straight into the dated folder, not into folders made of the name
    assert xlsx.parent.parent.name == "30-deliverables"
