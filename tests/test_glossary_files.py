"""#143: a client's glossary files are read like source files, never skipped
silently, and used at the trust the file deserves."""
from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient          # noqa: E402

from orbit8 import glossary_files, references as rf  # noqa: E402
from orbit8.actions import ActionContext, run as run_action  # noqa: E402
from test_references import (_job, _job_obj, _staged,  # noqa: E402
                             _upload, _walk)


@pytest.fixture
def client(tmp_path) -> TestClient:
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    jobs = tmp_path / "jobs"
    return TestClient(create_app(jobs_root=jobs,
                                 runner=JobRunner(jobs, dry_run=True)))


def _file(response, name):
    return next(f for f in response.json()["files"] if f["file"] == name)


def _approve_g1(client, jid):
    return client.post(f"/jobs/{jid}/approve", json={"gate": "G1", "by": "lead"})


# ------------------------------------------------------- column headers

@pytest.mark.parametrize("headers,source,target", [
    (["Source", "Target"], "Source", "Target"),
    (["原文", "译文"], "原文", "译文"),
    (["Term", "Translation"], "Term", "Translation"),
    (["源语言", "目标语言"], "源语言", "目标语言"),
    (["EN", "CN"], "EN", "CN"),
    (["English Term", "Chinese Term"], "English Term", "Chinese Term"),
    (["Key", "English", "Chinese (Simplified)"], "English", "Chinese (Simplified)"),
    (["Term", "Type", "Translation", "Notes"], "Term", "Translation"),
    (["ID", "原文", "译文", "备注"], "原文", "译文"),
])
def test_headers_clients_actually_use(headers, source, target):
    row = ["Sword" if h in (source,) else "剑" if h == target else "x"
           for h in headers]
    mapping, confidence, reasons = rf.propose_table(
        [headers, row], sheet="S", source_lang="en", locales=["zh"])
    assert (mapping.source, mapping.targets, confidence) == (
        source, {"zh": target}, "high"), reasons


def test_traditional_is_not_simplified_and_a_definition_is_not_a_translation():
    m, confidence, _ = rf.propose_table(
        [["English", "Chinese (Traditional)"], ["Sword", "劍"]], sheet="S",
        source_lang="en", locales=["zh"])
    assert confidence == "low" and m.targets == {}
    m, _c, _r = rf.propose_table(
        [["English", "Chinese (Traditional)"], ["Sword", "劍"]], sheet="S",
        source_lang="en", locales=["zh-TW"])
    assert m.targets == {"zh-TW": "Chinese (Traditional)"}
    # two Chinese columns: a term and its definition, not a translation
    m, confidence, _ = rf.propose_table(
        [["term", "definition"], ["剑", "一种武器"]], sheet="S",
        source_lang="zh", locales=["en"])
    assert confidence == "low"


# ------------------------------------------------------------ formats

def test_role_headers_and_a_flat_json_become_locked_terms(client):
    jid = _job(client)                              # zh → en
    _upload(client, jid, "terms.csv",
            "原文,译文\n传说之剑,Legendary Sword\n".encode(), kind="glossary")
    r = _upload(client, jid, "names.json", json.dumps(
        {"退出": "Quit"}, ensure_ascii=False).encode(), kind="glossary")
    assert _file(r, "terms.csv")["status"] == "ok"
    flat = _file(r, "names.json")
    assert (flat["status"], flat["reader"], flat["counts"]) == ("ok", "pairs",
                                                               {"en": 1})
    job = _job_obj(client, jid)
    _walk(job, "G1")
    staged = _staged(job)
    assert staged["传说之剑"]["translation"] == "Legendary Sword"
    assert staged["传说之剑"]["locked"] is True
    assert staged["退出"]["source"] == "client glossary names.json"


def test_a_glossary_po_and_tbx_still_read(client):
    from test_references import TBX
    jid = _job(client)
    po = ('msgid ""\nmsgstr ""\n"Language: en\\n"\n\n'
          'msgid "传说之剑"\nmsgstr "Legendary Sword"\n')
    r = _upload(client, jid, "terms.po", po.encode(), kind="glossary")
    assert _file(r, "terms.po")["status"] == "ok"
    r = _upload(client, jid, "terms.tbx", TBX.encode())
    tbx = _file(r, "terms.tbx")
    assert tbx["kind"] == "glossary" and tbx["reader"] == "tbx"
    assert tbx["sample"][0]["note"] == "the hero's blade"


# --------------------------------------------------------- never silent

def test_an_unread_glossary_blocks_g1_until_fixed_or_ignored(client):
    jid = _job(client)
    csv = "term,render,alt\n传说之剑,Legendary Sword,Sword\n".encode()
    r = _upload(client, jid, "odd.csv", csv, kind="glossary")
    odd = _file(r, "odd.csv")
    assert odd["status"] == "needs_mapping" and odd["blocks_g1"] is True
    job = _job_obj(client, jid)
    _walk(job, "G1")
    blocked = _approve_g1(client, jid)
    assert blocked.status_code == 409
    assert "client glossary odd.csv is not applied: pick its columns" in \
        blocked.json()["detail"]
    detail = client.get(f"/jobs/{jid}").json()
    assert any("odd.csv" in b for b in detail["gate_blockers"])

    r = client.put(f"/jobs/{jid}/references/glossary",
                   json={"file": "odd.csv", "ignored": True})
    assert r.status_code == 200, r.text
    assert _file(r, "odd.csv")["ignored"] is True
    assert _approve_g1(client, jid).status_code == 200


def test_picking_the_columns_unblocks_g1_and_merges_the_terms(client):
    jid = _job(client)
    _upload(client, jid, "odd.csv",
            "term,render,alt\n传说之剑,Legendary Sword,Sword\n".encode(),
            kind="glossary")
    job = _job_obj(client, jid)
    _walk(job, "G1")
    client.put(f"/jobs/{jid}/references/mapping", json={
        "file": "glossary/odd.csv",
        "mapping": {"header_row": 1, "source": "term",
                    "targets": {"en": "render"}}})
    assert _staged(job)["传说之剑"]["translation"] == "Legendary Sword"
    assert _approve_g1(client, jid).status_code == 200


# ------------------------------------------------------- trust, conflicts

def test_a_preferred_glossary_gives_unlocked_terms(client):
    jid = _job(client)
    _upload(client, jid, "old.csv", "原文,译文\n传说之剑,Old Sword\n".encode(),
            kind="glossary")
    r = client.put(f"/jobs/{jid}/references/glossary",
                   json={"file": "old.csv", "trust": "preferred"})
    assert _file(r, "old.csv")["trust"] == "preferred"
    job = _job_obj(client, jid)
    _walk(job, "G1")
    assert _staged(job)["传说之剑"]["locked"] is False


def test_two_files_that_disagree_are_reported_not_hidden(client):
    jid = _job(client)
    _upload(client, jid, "a.csv", "原文,译文\n传说之剑,Legendary Sword\n".encode(),
            kind="glossary")
    r = _upload(client, jid, "b.csv", "原文,译文\n传说之剑,Sword of Legend\n".encode(),
                kind="glossary")
    [clash] = _file(r, "a.csv")["conflicts"]
    assert clash["term"] == "传说之剑" and clash["used"] == "b.csv"
    assert [x["translation"] for x in clash["renderings"]] == [
        "Legendary Sword", "Sword of Legend"]
    job = _job_obj(client, jid)
    _walk(job, "G1")
    health = json.loads((job.store.stage_dir(3) / "health.en.json")
                        .read_text(encoding="utf-8"))["payload"]
    assert any(w["check"] == "client_conflict" and w["term"] == "传说之剑"
               for w in health["warnings"])


def test_coverage_says_which_terms_the_job_never_uses(client):
    jid = _job(client)
    _walk(_job_obj(client, jid), "G1")              # the strings are read
    r = _upload(client, jid, "terms.csv",
                "原文,译文\n传说之剑,Legendary Sword\n火球术,Fireball\n".encode(),
                kind="glossary")
    occurs = _file(r, "terms.csv")["occurs"]
    assert occurs == {"terms": 2, "found": 1, "missing": ["火球术"]}


def test_the_terminologist_is_told_the_client_terms_are_decided(client,
                                                                monkeypatch):
    from orbit8 import controller
    seen = {}
    real = controller.run_asset_stage

    def spy(provider, cfg, uniques, known_terms=None, domains=None):
        seen["known"] = known_terms
        return real(provider, cfg, uniques, known_terms=known_terms,
                    domains=domains)
    monkeypatch.setattr(controller, "run_asset_stage", spy)
    jid = _job(client)
    _upload(client, jid, "terms.csv", "原文,译文\n传说之剑,Legendary Sword\n".encode(),
            kind="glossary")
    _walk(_job_obj(client, jid), "G1")
    assert seen["known"] == {"传说之剑": {"en": "Legendary Sword"}}


# ------------------------------------------- the AI reads what nothing else can

ODD = "\n".join(["## weapons", "传说之剑 = Legendary Sword", "## ui",
                 "退出 = Quit"])
ODD_SCRIPT = '''
import sys
from orbit8_read import lines, emit
emit([{"key": f"l{n}", "source": a.strip(), "target": b.strip()}
      for n, line in lines(sys.argv[1]) if "=" in line
      for a, b in [line.split("=", 1)]])
'''


class Scripted:
    name, model, tokens_spent = "scripted", "s", 0.0

    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.prompts = []

    def complete(self, system, user, *, temperature=0.0, max_tokens=3000):
        self.prompts.append(user)
        return self.scripts.pop(0)


def test_ai_reads_an_odd_glossary_and_a_person_confirms(client):
    jid = _job(client)
    r = _upload(client, jid, "terms.csv", ODD.encode(), kind="glossary")
    assert _file(r, "terms.csv")["blocks_g1"] is True
    job = _job_obj(client, jid)
    model = Scripted(ODD_SCRIPT)
    out = run_action("read_reference_file", job, {"file": "terms.csv"},
                     ActionContext(by="ed", factory=lambda _l: model))
    assert out["result"]["count"] == 2
    assert "glossary (termbase)" in model.prompts[0]
    pending = _file(client.get(f"/jobs/{jid}/references"), "terms.csv")
    assert pending["status"] == "script_pending" and pending["blocks_g1"]
    r = client.put(f"/jobs/{jid}/references/glossary/script/confirm",
                   params={"file": "terms.csv"})
    assert r.status_code == 200, r.text
    done = _file(r, "terms.csv")
    assert done["status"] == "ok" and "blocks_g1" not in done
    _walk(job, "G1")
    assert _staged(job)["退出"]["translation"] == "Quit"


def test_the_chat_sees_a_glossary_that_holds_g1(client):
    from orbit8.orchestrator import ChatOrchestrator
    jid = _job(client)
    _upload(client, jid, "odd.csv",
            "term,render,alt\n传说之剑,Legendary Sword,Sword\n".encode(),
            kind="glossary")
    chat = ChatOrchestrator(_job_obj(client, jid), None, operator="ed",
                            dry_run=True)
    [line] = chat._glossary_facts()
    assert line.startswith("[job facts] client glossary odd.csv: needs_mapping")
    assert "blocks G1: pick its columns" in line
    assert glossary_files.blockers(_job_obj(client, jid))
