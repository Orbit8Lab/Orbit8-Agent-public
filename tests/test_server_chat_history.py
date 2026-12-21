"""Chat history that survives a refresh or a restart, live activity while
a reply is pending, and per-locale progress on the job detail."""
from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient          # noqa: E402

import orbit8.server.chat as chat_mod              # noqa: E402
from orbit8.controller import Job                  # noqa: E402
from orbit8.server import chat_history             # noqa: E402
from orbit8.server.app import create_app           # noqa: E402
from orbit8.server.runner import JobRunner         # noqa: E402


def _call(tool, args=None, message=None):
    return json.dumps({"tool": tool, "args": args or {}, "message": message})


class Scripted:
    """A provider whose replies are scripted; `on_call` lets a test look
    at server state while the turn is still in flight."""
    name, model, tokens_spent = "scripted", "test", 0.0

    def __init__(self, outputs, on_call=None):
        self.outputs = list(outputs)
        self.on_call = on_call
        self.prompts = []

    def complete(self, system, user, **_):
        self.prompts.append(user)
        if self.on_call:
            self.on_call(len(self.prompts))
        return self.outputs.pop(0)


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(
        jobs_root=tmp_path / "jobs",
        runner=JobRunner(tmp_path / "jobs", dry_run=True)))


def _job(client: TestClient) -> str:
    r = client.post("/jobs",
                    files={"file": ("s.json", io.BytesIO(b'{"K":"v"}'))},
                    data={"game": "G", "source_lang": "zh",
                          "target_locales": "en,ja", "autostart": "false"})
    return r.json()["job_id"]


def _provider(monkeypatch, provider):
    monkeypatch.setattr(chat_mod, "build_provider", lambda *a, **k: provider)


# ------------------------------------------------------------- history

def test_history_records_both_sides_with_the_sender(client, monkeypatch):
    jid = _job(client)
    _provider(monkeypatch, Scripted([
        _call("status"), _call("respond", message="It is at INTAKE.")]))
    assert client.post(f"/jobs/{jid}/chat",
                       json={"message": "where are we?"}).status_code == 200

    msgs = client.get(f"/jobs/{jid}/chat/history").json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[0]["content"] == "where are we?"
    assert msgs[1]["content"] == "It is at INTAKE."
    assert msgs[1]["actions"][0]["tool"] == "status"
    assert msgs[1]["model"] == "scripted/test"


def test_history_survives_a_restart_and_is_replayed(client, monkeypatch,
                                                    tmp_path):
    """A new app (a deploy) shows the old conversation, and the new
    session's model sees it — so a follow-up still has context."""
    jid = _job(client)
    _provider(monkeypatch, Scripted([_call("respond", message="Glossary has 40 terms.")]))
    client.post(f"/jobs/{jid}/chat", json={"message": "how big is the glossary?"})

    restarted = TestClient(create_app(
        jobs_root=tmp_path / "jobs",
        runner=JobRunner(tmp_path / "jobs", dry_run=True)))
    assert len(restarted.get(f"/jobs/{jid}/chat/history").json()["messages"]) == 2

    second = Scripted([_call("respond", message="ok")])
    _provider(monkeypatch, second)
    restarted.post(f"/jobs/{jid}/chat", json={"message": "and now?"})
    assert "Glossary has 40 terms." in second.prompts[0]


def test_a_failed_turn_is_recorded_as_an_error(client, monkeypatch):
    jid = _job(client)

    class Broken(Scripted):
        def complete(self, *a, **k):
            raise RuntimeError("provider down")

    _provider(monkeypatch, Broken([]))
    r = client.post(f"/jobs/{jid}/chat", json={"message": "hi"})
    assert r.status_code == 502
    msgs = client.get(f"/jobs/{jid}/chat/history").json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "error"]
    assert "provider down" in msgs[1]["content"]


def test_history_limit_and_torn_line(tmp_path: Path):
    job_dir = tmp_path / "j"
    for i in range(5):
        chat_history.append(job_dir, role="user", content=str(i))
    with chat_history.history_path(job_dir).open("a") as fh:
        fh.write('{"role": "assist')                # crash mid-write
    assert [e["content"] for e in chat_history.read(job_dir, limit=2)] == ["3", "4"]


def test_history_is_not_listed_as_a_job_file(client, monkeypatch):
    jid = _job(client)
    _provider(monkeypatch, Scripted([_call("respond", message="hi")]))
    client.post(f"/jobs/{jid}/chat", json={"message": "hello"})
    paths = [f["path"] for f in client.get(f"/jobs/{jid}/files").json()]
    assert not any("/chat/" in p for p in paths)


# ------------------------------------------------------------ activity

def test_activity_shows_tools_while_a_reply_is_pending(client, monkeypatch):
    jid = _job(client)
    seen = {}

    def peek(n):
        # Called by the model on its 2nd step: `status` has already run.
        if n == 2:
            seen.update(client.get(f"/jobs/{jid}/chat/activity").json())

    _provider(monkeypatch, Scripted(
        [_call("status"), _call("respond", message="done")], on_call=peek))
    client.post(f"/jobs/{jid}/chat", json={"message": "status please"})

    assert seen["message"] == "status please"
    assert [t["tool"] for t in seen["tools_done"]] == ["status"]
    assert seen["tool"] is None                     # model is thinking again
    # idle afterwards
    assert client.get(f"/jobs/{jid}/chat/activity").json() is None


def test_activity_tracks_the_tool_in_flight():
    turn = chat_mod._Activity("tester", "run lqa")
    turn.start("(thinking)")
    assert turn.out().tool is None
    turn.start("lqa_run")
    out = turn.out()
    assert out.tool == "lqa_run" and out.tool_started_at
    turn.start("(thinking)")
    assert [t.tool for t in turn.out().tools_done] == ["lqa_run"]


# ------------------------------------------------------------ progress

def _seed_run_db(path: Path, statuses):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE segments (uid TEXT PRIMARY KEY, "
                 "text TEXT, keys_json TEXT, status TEXT)")
    conn.executemany("INSERT INTO segments VALUES (?, '', '[]', ?)",
                     [(str(i), s) for i, s in enumerate(statuses)])
    conn.commit()
    conn.close()


def test_job_detail_reports_per_locale_counts(client, tmp_path):
    jid = _job(client)
    runs = tmp_path / "jobs" / jid / "runs"
    _seed_run_db(runs / "en.db",
                 ["accepted"] * 6 + ["pending"] * 3 + ["flagged"])
    detail = client.get(f"/jobs/{jid}").json()
    [en] = detail["locales"]                        # ja has no DB yet
    assert (en["locale"], en["total"], en["done"]) == ("en", 10, 6)
    assert en["by_status"] == {"accepted": 6, "pending": 3, "flagged": 1}
    # reading did not create the missing ja database
    assert not (runs / "ja.db").exists()


def test_job_detail_reports_run_timing(client, tmp_path):
    jid = _job(client)
    assert client.get(f"/jobs/{jid}").json()["run"] is None
    client.post(f"/jobs/{jid}/run")
    client.app.state.runner.join(jid, timeout=30)
    run = client.get(f"/jobs/{jid}").json()["run"]
    assert run["started_at"] and run["step_started_at"]
    assert run["steps_done"] >= 1
