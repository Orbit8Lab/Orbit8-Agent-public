"""Free text that becomes a filename: tool args, locales, genres, dates.
Follow-up to issue #25 — the game-name crash had siblings."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from orbit8.controller import Job
from orbit8.memory import TenantMemory
from orbit8.orchestrator import ChatOrchestrator
from orbit8.safe_names import (is_locale, safe_filename_part,
                               sanitize_tool_args)
from orbit8.schemas import IntakeBrief


@pytest.mark.parametrize("raw,safe", [
    ("zh-audit", "zh-audit"),                  # ordinary names unchanged
    ("审计 第一轮", "审计 第一轮"),
    ("11/11/2026", "11-11-2026"),
    ("../../etc/passwd", "etc-passwd"),
    ("..", ""),
    ('a:b*c?"d<e>f|g', "a-b-c-d-e-f-g"),
])
def test_safe_filename_part(raw, safe):
    assert safe_filename_part(raw) == safe


@pytest.mark.parametrize("code,ok", [
    ("en", True), ("zh", True), ("zh-CN", True), ("zh-Hans", True),
    ("pt_BR", True), ("es-419", True),
    ("zh/Hans", False), ("../en", False), ("", False), ("chinese!", False),
])
def test_is_locale(code, ok):
    assert is_locale(code) is ok


def test_sanitize_tool_args_only_touches_identifiers():
    args = {"name": "zh/final", "out_name": "../x", "tag": "v1/2",
            "timestamp": "2026/11/12", "out_dir": "30-deliverables/a",
            "files": ["a/b.po"], "no_suggestions": True}
    out = sanitize_tool_args(args)
    assert out["name"] == "zh-final"
    assert out["out_name"] == "x"
    assert out["tag"] == "v1-2"
    assert out["timestamp"] == "2026-11-12"
    # real paths and non-strings are someone else's job (_confine)
    assert out["out_dir"] == "30-deliverables/a"
    assert out["files"] == ["a/b.po"]
    assert out["no_suggestions"] is True
    assert args["name"] == "zh/final"          # caller's dict untouched


def test_unusable_identifier_falls_back_to_default():
    assert "name" not in sanitize_tool_args({"name": "../.."})


def test_read_artifact_cannot_traverse(tmp_path: Path):
    """`name` used to go straight into a path, so "../../job" read
    job.json (or anything else) through the chat tool."""
    intake = IntakeBrief(game="G", source_lang="en", target_locales=["zh"])
    job = Job.init(tmp_path / "jobs", "j", intake=intake, source_files=[])
    call = json.dumps({"tool": "read_artifact",
                       "args": {"stage": 0, "name": "../job"}})
    done = json.dumps({"tool": "respond", "args": {}, "message": "ok"})

    class Scripted:
        name, model, tokens_spent = "s", "t", 0.0

        def __init__(self):
            self.out = [call, done]

        def complete(self, system, user, **_):
            return self.out.pop(0)

    chat = ChatOrchestrator(job, Scripted(), operator="t", dry_run=True)
    chat.turn("read it")
    result = [t for t in chat.trace if t.get("event") == "tool"][-1]
    assert "approvals" not in str(result.get("result"))


def test_genre_glossary_ignores_path_like_genres(tmp_path: Path):
    mem = TenantMemory(tmp_path, "t")
    secret = tmp_path / "tenants" / "secret.json"
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text('{"leak": "yes"}')
    # "../.." from genre/<genre>/ climbs out to tenants/
    assert mem.genre_glossary("../..", "secret") == {}
    good = mem.dir / "genre" / "rpg" / "zh.json"
    good.parent.mkdir(parents=True)
    good.write_text('{"Sword": "剑"}')
    assert mem.genre_glossary("rpg", "zh") == {"Sword": "剑"}


# ------------------------------------------------------------ job creation

fastapi = pytest.importorskip("fastapi")


@pytest.mark.parametrize("locales,status", [
    ("zh,ja", 201), ("zh-CN,pt-BR", 201), ("zh/Hans", 400), ("../x", 400)])
def test_job_creation_validates_locales(tmp_path: Path, locales, status):
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    client = TestClient(create_app(
        jobs_root=tmp_path / "jobs",
        runner=JobRunner(tmp_path / "jobs", dry_run=True)))
    r = client.post("/jobs", files={"file": ("s.json", io.BytesIO(b"{}"),
                                             "application/json")},
                    data={"game": "G", "source_lang": "en",
                          "target_locales": locales, "autostart": "false"})
    assert r.status_code == status, r.text
