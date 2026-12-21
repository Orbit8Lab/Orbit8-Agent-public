"""Help and documentation text labelled "ui" (#106 follow-up).

A job of 66 strings from a game's help pages, tips and readme had all 55
AI labels set to "ui": the AI never saw the file path (txts/help/…), the
type guide offered nothing for explanatory text, the path rules did not
know /help or /readme, and nothing questioned a batch where every label
was the same.

The first fix (#115) overcorrected: it typed every string in those
folders system, page titles included. Those files mix headings (ui),
explanations (system) and notes on game things (item_desc), so the AI
decides by content and sees the path; no folder rule decides.
"""
from __future__ import annotations

import json
import re

from orbit8 import source_analysis as sa
from orbit8.classify import (CONFIDENCE, DOUBTED_CONFIDENCE, classify_batch,
                             classify_by_location, looks_like_heading,
                             looks_like_prose)
from orbit8.schemas import Domain

HELP = ("On the left side is a list of all clients including you. You can set "
        "your role with the button following your nickname.")


class Recorder:
    """Answers every item with one type, and keeps the prompts."""
    name, model = "fake", "t"
    tokens_spent = 0.0

    def __init__(self, domain="ui"):
        self.domain, self.prompts = domain, []

    def complete(self, system, user, *, temperature=0.0, max_tokens=2000):
        self.prompts.append(user)
        keys = re.findall(r"^### (\S+)$", user, flags=re.M)
        return json.dumps({"items": [{"key": k, "domain": self.domain,
                                      "confidence": 1.0}
                                     for k in keys if k != "END"]})


def test_mixed_folders_are_left_to_the_ai():
    for path in ("../../data/txts/help/multiplayer_help.lua:12",
                 "../../data/txts/README.lua:11",
                 "../../data/txts/ABOUT.lua:7",
                 "../../data/txts/LICENSE.lua:14",
                 "../../data/txts/developers.lua:20",
                 "../../data/txts/tips/editor.lua:8",
                 "/Game/UI/Help/Controls.Controls_C:Body",   # not ui by /ui
                 "data/docs/manual.lua:3"):
        assert classify_by_location(path) is None, path
    assert classify_by_location("/Game/UI/Menu/Main.Main_C:Title")[0] == Domain.UI
    assert classify_by_location("/Game/Errors/Net.Net_C:Lost")[0] == Domain.SYSTEM
    assert classify_by_location("data/world/critters/dock.lua:1") is None


def test_a_mixed_file_goes_to_the_ai_even_on_first_classification():
    ai = Recorder("system")
    labels = classify_batch([("t", "Map details", "data/txts/help/game.lua:3")],
                            provider=ai)
    assert labels["t"].source == "llm"


def test_the_guide_types_by_content_not_by_folder():
    ai = Recorder()
    classify_batch([("k", "Client settings", "data/txts/help/lobby.lua:11")],
                   provider=ai)
    prompt = ai.prompts[0]
    assert "not by the file it comes from" in prompt
    assert "titles or headings of pages, sections and lists" in prompt
    assert "including a tip about using them" in prompt         # item_desc
    assert "A sentence or paragraph is never ui" in prompt


def test_a_heading_labelled_system_is_doubted():
    assert looks_like_heading("Map details")
    assert not looks_like_heading("Closed.")
    assert not looks_like_heading("Report it here:")
    labels = classify_batch([("title", "Sound Effects", ""), ("body", HELP, "")],
                            provider=Recorder("system"))
    assert labels["title"].confidence == DOUBTED_CONFIDENCE
    assert "reads as a heading" in labels["title"].evidence
    assert labels["body"].confidence == CONFIDENCE["llm"]


def test_the_ai_sees_each_strings_location_and_a_guide_for_help_text():
    ai = Recorder()
    classify_batch([("k1", "Client settings", "data/scripting/lobby.lua:11")],
                   provider=ai)
    prompt = ai.prompts[0]
    assert "file: data/scripting/lobby.lua:11\nClient settings" in prompt
    assert "help-page text, tutorials and hints" in prompt


def test_prose_labelled_ui_is_doubted_short_labels_are_not():
    assert looks_like_prose(HELP)
    assert not looks_like_prose("Client settings")
    labels = classify_batch([("long", HELP, ""), ("short", "Client settings", "")],
                            provider=Recorder("ui"))
    assert labels["long"].confidence == DOUBTED_CONFIDENCE
    assert not labels["long"].trusted
    assert "reads as prose" in labels["long"].evidence
    assert labels["short"].confidence == CONFIDENCE["llm"]
    # prose the AI calls system is not doubted
    other = classify_batch([("long", HELP, "")], provider=Recorder("system"))
    assert other["long"].confidence == CONFIDENCE["llm"]


def test_reclassify_skips_rules_but_keeps_the_location():
    ai = Recorder("system")
    labels = classify_batch([("k", "Tip text", "data/txts/tips/general.lua:3")],
                            provider=ai, rules=False)
    assert labels["k"].source == "llm"                 # not the path rule
    assert "file: data/txts/tips/general.lua:3" in ai.prompts[0]


def test_uniform_and_prose_labels_are_warned(monkeypatch):
    rows = [{"type": "ui", "source": "llm", "text": f"Label {i}"} for i in range(24)]
    rows.append({"type": "ui", "source": "llm", "text": HELP})
    rows.append({"type": "system", "source": "location", "text": "A tip."})
    monkeypatch.setattr(sa, "strings", lambda job: rows)
    warnings = sa.label_warnings(object())
    assert warnings[0].startswith("The AI gave 25 of its 25 labels the type ui")
    assert warnings[1].startswith("1 string(s) labelled ui read like sentences")
    mixed = rows[:10] + [{"type": "dialogue", "source": "llm", "text": "Hi"}] * 15
    monkeypatch.setattr(sa, "strings", lambda job: mixed)
    assert sa.label_warnings(object()) == []
