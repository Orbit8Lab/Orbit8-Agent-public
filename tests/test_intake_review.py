"""#64: an AI-written intake script is confirmed or corrected by a person
before ingest, and a confirmed one is kept for the client.

Done when (from the issue):
- a one-sentence correction produces a revised script;
- a second job with the same layout runs with zero model calls;
- another tenant's job does not see the script.
"""
from __future__ import annotations

import io
from pathlib import Path

import pytest

from orbit8 import intake_review as ir
from orbit8.controller import Job
from orbit8.schemas import IntakeBrief

pytest.importorskip("fastapi")

#: A key = value file with comments: no built-in reader (.cfg).
CFG = "".join(f"# screen {i}\nUI_{i:02d} = 第{i}关：击败{i}个敌人\n"
              for i in range(1, 13))

#: Reads every line but drops the comment above it (passes the checks).
NO_CONTEXT = '''import sys
from orbit8_read import lines, emit
out = []
for _n, line in lines(sys.argv[1]):
    if "=" in line and not line.startswith("#"):
        k, v = line.split("=", 1)
        out.append({"key": k.strip(), "text": v.strip()})
emit(out)
'''
#: The same, with the comment above each line as its context.
WITH_CONTEXT = '''import sys
from orbit8_read import lines, emit
out, note = [], None
for _n, line in lines(sys.argv[1]):
    if line.startswith("#"):
        note = line.lstrip("# ").strip()
    elif "=" in line:
        k, v = line.split("=", 1)
        out.append({"key": k.strip(), "text": v.strip(), "context": note})
emit(out)
'''

LEAD = ("lead", "lead-password-1")                  # a lead of acme
GLOBEX = ("gina", "gina-password-1")                # a lead of globex


class Scripted:
    """The model: answers with the given scripts in turn, counts calls."""
    name, model, tokens_spent = "scripted", "v1", 0.0

    def __init__(self, *scripts):
        self.scripts, self.prompts = list(scripts), []

    def complete(self, system, user, **_kw):
        self.prompts.append(user)
        return self.scripts.pop(0)


@pytest.fixture
def web(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    # Two client organizations, a lead in each (#154): the script one
    # confirms is reused for its own jobs and invisible to the other.
    from orbit8.server.accounts import AccountStore, default_db_path
    monkeypatch.delenv("ORBIT8_BASIC_AUTH", raising=False)
    accounts = AccountStore(default_db_path(tmp_path / "jobs"))
    for tenant, (user, password) in (("acme", LEAD), ("globex", GLOBEX)):
        accounts.create_tenant(tenant)
        accounts.create_user(user, password, tenant_id=tenant, role="lead")
    model = {"now": Scripted()}
    runner = JobRunner(tmp_path / "jobs",
                       provider_factory=lambda locale: model["now"])
    client = TestClient(create_app(jobs_root=tmp_path / "jobs", runner=runner))

    def new_job(tenant="acme"):
        made = client.post("/jobs", auth=LEAD if tenant == "acme" else GLOBEX,
                           files={
            "file": ("strings.cfg", io.BytesIO(CFG.encode("utf-8")))},
            data={"game": "G", "source_lang": "zh", "target_locales": "ja",
                  "tenant_id": tenant, "autostart": "true"})
        assert made.status_code == 201, made.text
        return made.json()["job_id"]

    return (client, runner, model, new_job,
            client.app.state.tenant_roots.root_for("acme"))


def _file(client, jid, auth=LEAD):
    body = client.get(f"/jobs/{jid}/sources", auth=auth).json()
    return body, body["files"][0]


def test_confirm_correct_and_reuse_for_the_client(web):
    client, runner, model, new_job, root = web

    # a web job with a file no built-in reader knows does not start
    jid = new_job()
    body, f = _file(client, jid)
    assert f["status"] == "needs_script" and not body["ready"]
    assert runner.state(jid).status == "idle"

    # read it with AI: written, checked, and waiting for a person
    model["now"] = Scripted(NO_CONTEXT)
    client.post(f"/jobs/{jid}/sources/script", auth=LEAD,
                json={"file": "strings.cfg"})
    runner.join(jid, 20)
    body, f = _file(client, jid)
    assert f["status"] == "needs_confirmation" and not body["ready"]
    assert f["count"] == 12 and f["script"]["state"] == "pending"
    from orbit8.server import chat_history
    report = chat_history.read(Job(root, jid).store.job_dir)[-1]["content"]
    assert "The script reads 12 strings from strings.cfg" in report
    assert f["sample"][0] == {"key": "UI_01", "text": "第1关：击败1个敌人",
                              "context": None}
    assert f["script"]["checks"]["passed"]

    # one sentence of correction produces a revised script
    model["now"] = Scripted(WITH_CONTEXT)
    client.post(f"/jobs/{jid}/sources/script", auth=LEAD, json={
        "file": "strings.cfg",
        "correction": "the comment above each line is its context"})
    runner.join(jid, 20)
    prompt = model["now"].prompts[0]
    assert "the comment above each line is its context" in prompt
    assert "out.append({\"key\": k.strip(), \"text\": v.strip()})" in prompt
    body, f = _file(client, jid)
    assert f["sample"][0]["context"] == "screen 1"
    assert f["script"]["corrections"] == [
        "the comment above each line is its context"]
    assert f["status"] == "needs_confirmation"

    # confirmed: the job can start, and the client keeps the script
    body = client.put(f"/jobs/{jid}/sources/script/confirm", auth=LEAD,
                      json={"file": "strings.cfg"}).json()
    assert body["ready"] and body["files"][0]["status"] == "ok"
    assert body["files"][0]["script"]["confirmed_by"] == "lead"
    assert len(ir.LayoutLibrary(root, "acme").entries()) == 1

    # ingest reads the file with the confirmed script, no model call
    model["now"] = Scripted()                         # any call would fail
    job = Job(root, jid)
    path = next(p for p in job.control["source_files"])
    records = job._adapter_fallback(model["now"], dry_run=False)(Path(path))
    assert len(records) == 12 and records[0].context == "screen 1"
    assert model["now"].prompts == []

    # a second job of the same client and layout: read with zero model calls
    second = new_job()
    body, f = _file(client, second)
    assert f["status"] == "ok" and f["script"]["origin"] == "library"
    assert f["count"] == 12 and body["ready"]
    # ready, so it started on its own; no model call was about reading it
    assert not any("Write the script now" in p for p in model["now"].prompts)
    runner.join(second, 10)

    # another client's job does not see it
    other = new_job(tenant="globex")
    _body, f = _file(client, other, auth=GLOBEX)
    assert f["status"] == "needs_script" and f["script"] is None


def test_ingest_refuses_an_unconfirmed_script(tmp_path):
    src = tmp_path / "strings.cfg"
    src.write_text(CFG, encoding="utf-8")
    job = Job.init(tmp_path / "jobs", "gate", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["ja"]),
        source_files=[str(src)])
    job.store.save_control({**job.control, "confirm_intake_scripts": True})
    model = Scripted()
    fallback = job._adapter_fallback(model, dry_run=False)
    with pytest.raises(ValueError, match="no confirmed intake script"):
        fallback(src)
    ir.write(job, src, Scripted(NO_CONTEXT))
    with pytest.raises(ValueError, match="not confirmed yet"):
        fallback(src)
    ir.confirm(job, src, by="pm")
    assert len(fallback(src)) == 12
    assert model.prompts == []


def test_a_cli_job_still_writes_and_uses_the_script_itself(tmp_path):
    src = tmp_path / "strings.cfg"
    src.write_text(CFG, encoding="utf-8")
    job = Job.init(tmp_path / "jobs", "cli", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["ja"]),
        source_files=[str(src)])
    records = job._adapter_fallback(Scripted(NO_CONTEXT), dry_run=False)(src)
    assert len(records) == 12


def test_similar_confirmed_scripts_are_the_agents_first_templates(tmp_path):
    lib = ir.LayoutLibrary(tmp_path, "acme")
    lib.save("aaa", WITH_CONTEXT, {"suffix": ".cfg", "kind": "text",
                                   "confirmed_at": "2026-11-18T00:00:00"})
    lib.save("bbb", "print(1)", {"suffix": ".txt", "kind": "text"})
    assert [t for t, _ in lib.near(".cfg", "text")] == ["client-layout-aaa"]
    assert lib.near(".cfg", "text", exclude="aaa") == []
    lib.save("aaa", NO_CONTEXT, {"suffix": ".cfg", "kind": "text"})
    assert lib.get("aaa").script == NO_CONTEXT
    assert (tmp_path / "tenants/acme/layouts/aaa/script.v1.py").read_text(
        encoding="utf-8") == WITH_CONTEXT                # kept, not lost
    with pytest.raises(ir.ReviewError):
        ir.LayoutLibrary(tmp_path, "../other")
