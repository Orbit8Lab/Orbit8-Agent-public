"""The reply language the operator picks keeps every reply, the opening
and the suggested questions in one language."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from orbit8 import reply_language as rl

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient          # noqa: E402

from orbit8.server.app import create_app           # noqa: E402
from orbit8.server.runner import JobRunner         # noqa: E402


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    runner = JobRunner(tmp_path / "jobs", dry_run=True)
    return TestClient(create_app(jobs_root=tmp_path / "jobs", runner=runner))


def _job(client: TestClient) -> str:
    r = client.post("/jobs",
                    files={"file": ("s.json", io.BytesIO(b'{"K":"v"}'))},
                    data={"game": "G", "source_lang": "zh",
                          "target_locales": "en", "autostart": "false"})
    return r.json()["job_id"]


def test_the_choices():
    assert rl.normalize(None) is None and rl.normalize("auto") is None
    assert rl.normalize("zh") == "zh"
    with pytest.raises(ValueError, match="unknown"):
        rl.normalize("klingon")
    assert rl.rule(None) == ""
    assert "Simplified Chinese" in rl.rule("zh")
    assert "do not translate them" in rl.rule("en")


def test_each_turn_is_told_the_language_its_person_chose(client, monkeypatch):
    import orbit8.server.chat as chat_mod
    systems = []

    class Provider:
        name, model, tokens_spent = "f", "m", 0.0

        def complete(self, system, user, **kw):
            systems.append(system)
            return json.dumps({"tool": "respond", "args": {},
                               "message": "好的"})

    monkeypatch.setattr(chat_mod, "build_provider",
                        lambda *a, **k: Provider())
    jid = _job(client)
    ok = client.post(f"/jobs/{jid}/chat",
                     json={"message": "what now?", "language": "zh"})
    assert ok.status_code == 200, ok.text
    assert "REPLY LANGUAGE" in systems[-1] and "Simplified Chinese" in systems[-1]
    # the next person, on the same shared session, matches their messages
    client.post(f"/jobs/{jid}/chat", json={"message": "and then?"})
    assert "REPLY LANGUAGE" not in systems[-1]
    bad = client.post(f"/jobs/{jid}/chat",
                      json={"message": "hi", "language": "xx"})
    assert bad.status_code == 422


def test_the_opening_and_suggestions_follow_it(client):
    jid = _job(client)
    en = client.get(f"/jobs/{jid}/chat/opening").json()
    zh = client.get(f"/jobs/{jid}/chat/opening",
                    params={"language": "zh"}).json()
    assert en["message"] != zh["message"]
    assert "**G**" in zh["message"] and ("等待" in zh["message"]
                                         or "阶段" in zh["message"])
    assert all(any("一" <= ch <= "鿿" for ch in q)
               for q in zh["suggestions"])
    assert client.get(f"/jobs/{jid}/chat/opening",
                      params={"language": "xx"}).status_code == 422


def test_every_gate_has_a_chinese_explanation():
    from orbit8.controller import GATE_NAMES
    from orbit8.server.explain import GATE_LABEL_ZH, GATE_MEANING_ZH
    assert set(GATE_LABEL_ZH) == set(GATE_NAMES)
    assert set(GATE_MEANING_ZH) == set(GATE_NAMES)
