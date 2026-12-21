"""Operator, client and contractor organizations (#154).

Orbit8 (the operator, the `default` organization) sees every project and
decides which client it belongs to. Acme and Globex (clients)
each see only their own. A contractor sees only the post-editing work
assigned to its users by name, and never which client it is for.
"""
from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.routing import APIRoute                 # noqa: E402
from fastapi.testclient import TestClient            # noqa: E402

from orbit8.server import accounts_cli                              # noqa: E402
from orbit8.server.accounts import (AccountError, AccountStore,     # noqa: E402
                                    default_db_path)
from orbit8.server.app import (CONTRACTOR_ROUTES, UNGUARDED,      # noqa: E402
                               create_app)
from orbit8.server.runner import JobRunner                          # noqa: E402

OSCAR = ("oscar", "oscar-password-1")      # Orbit8 lead
OLGA = ("olga", "olga-password-12")        # Orbit8 member
SAM = ("sam", "sam-password-123")          # Acme lead
KIM = ("kim", "kim-password-123")          # Globex lead
CORA = ("cora", "cora-password-1")         # contractor (role lead: ignored)
CARL = ("carl", "carl-password-1")         # contractor

PO = ('msgid ""\nmsgstr ""\n"Language: zh\\n"\n'
      '"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
      'msgctxt "K1"\nmsgid "Start Game"\nmsgstr "开始"\n\n'
      'msgctxt "K2"\nmsgid "Quit"\nmsgstr "退出"\n\n'
      'msgctxt "K3"\nmsgid "Load"\nmsgstr "载入"\n')


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.delenv("ORBIT8_BASIC_AUTH", raising=False)
    monkeypatch.delenv("ORBIT8_PE_LEADS", raising=False)
    jobs = tmp_path / "data" / "jobs"
    store = AccountStore(default_db_path(jobs))
    store.create_tenant("acme", "Acme")
    store.create_tenant("globex", "Globex")
    store.create_tenant("linguists", "Linguists Ltd", kind="contractor")
    store.create_user(*OSCAR, role="lead")
    store.create_user(*OLGA, role="member")
    store.create_user(*SAM, tenant_id="acme", role="lead")
    store.create_user(*KIM, tenant_id="globex", role="lead")
    store.create_user(*CORA, tenant_id="linguists", role="lead")
    store.create_user(*CARL, tenant_id="linguists")
    return TestClient(create_app(jobs_root=jobs,
                                 runner=JobRunner(jobs, dry_run=True)))


def _job(client, auth, **form):
    data = {"game": "G", "source_lang": "en", "target_locales": "zh",
            "autostart": "false", **form}
    r = client.post("/jobs", auth=auth, data=data, files={
        "file": ("s.json", io.BytesIO(b'{"K1": "Start Game"}'))})
    assert r.status_code == 201, r.text
    return r.json()


def _session(client, auth=SAM):
    r = client.post("/pe/sessions/import", auth=auth, data={
        "locale": "zh", "source_lang": "en"},
        files={"file": ("g.po", io.BytesIO(PO.encode()))})
    assert r.status_code == 201, r.text
    return r.json()


def _split(client, session_id, *people, auth=OSCAR):
    """Assign the session in len(people) parts, one person each."""
    r = client.post(f"/pe/sessions/{session_id}/assignments", auth=auth,
                    json={"mode": "count",
                          "assignments": [{"assignee": p} for p in people]})
    return r


def _ids(client, path, auth):
    return [j["job_id"] for j in client.get(path, auth=auth).json()]


# ------------------------------------------------------------- operator

def test_the_operator_sees_every_clients_projects(client):
    mine = _job(client, SAM)["job_id"]
    link = _job(client, KIM)["job_id"]
    assert set(_ids(client, "/jobs", OSCAR)) == {mine, link}
    assert set(_ids(client, "/jobs", OLGA)) == {mine, link}
    assert client.get(f"/jobs/{mine}", auth=OSCAR).status_code == 200
    names = {j["tenant_id"]: j["tenant_name"]
             for j in client.get("/jobs", auth=OSCAR).json()}
    assert names == {"acme": "Acme", "globex": "Globex"}
    assert _ids(client, "/jobs?tenant_id=acme", OSCAR) == [mine]


def test_clients_see_only_their_own(client):
    mine = _job(client, SAM)["job_id"]
    link = _job(client, KIM)["job_id"]
    assert _ids(client, "/jobs", SAM) == [mine]
    assert _ids(client, "/jobs?tenant_id=globex", SAM) == [mine]
    assert client.get(f"/jobs/{link}", auth=SAM).status_code == 404


def test_the_operator_files_a_project_under_a_client(client):
    job = _job(client, OSCAR, tenant_id="acme")
    assert job["tenant_id"] == "acme"
    assert _ids(client, "/jobs", SAM) == [job["job_id"]]
    assert _ids(client, "/jobs", KIM) == []
    # …never under a contractor, and only an organization that exists
    for bad in ("linguists", "nobody"):
        r = client.post("/jobs", auth=OSCAR, data={
            "game": "G", "source_lang": "en", "target_locales": "zh",
            "tenant_id": bad}, files={"file": ("s.json", io.BytesIO(b"{}"))})
        assert r.status_code == 400, bad


def test_a_client_cannot_file_a_project_elsewhere(client):
    job = _job(client, SAM, tenant_id="globex")
    assert job["tenant_id"] == "acme"


def test_organizations_listed_are_all_for_the_operator_only(client):
    every = {o["id"]: o["kind"]
             for o in client.get("/orgs", auth=OSCAR).json()}
    assert every == {"default": "operator", "acme": "client",
                     "globex": "client", "linguists": "contractor"}
    assert [o["id"] for o in client.get("/orgs", auth=SAM).json()] == [
        "acme"]
    assert [o["id"] for o in client.get("/orgs", auth=CORA).json()] == [
        "linguists"]


def test_the_operator_moves_a_project_to_another_client(client, tmp_path):
    jid = _job(client, SAM)["job_id"]
    # A post-editing session of the job (a fresh job has no translations
    # to open one from, so it is made in the store).
    sid = client.app.state.pe_store.create_session(
        tenant_id="acme", job_id=jid, locale="zh", source_lang="en",
        scope="all", by="sam",
        segments=[{"uid": "K1", "source": "Start", "mt_target": "开始"}])["id"]
    assert client.get(f"/pe/sessions/{sid}", auth=SAM).status_code == 200
    r = client.post(f"/jobs/{jid}/organization", auth=OSCAR,
                    json={"tenant_id": "globex"})
    assert r.status_code == 200, r.text
    assert r.json()["tenant_id"] == "globex"
    assert client.get(f"/jobs/{jid}", auth=SAM).status_code == 404
    assert client.get(f"/jobs/{jid}", auth=KIM).status_code == 200

    data = tmp_path / "data"
    assert not (data / "tenants" / "acme" / "jobs" / jid).exists()
    moved = data / "tenants" / "globex" / "jobs" / jid
    control = json.loads((moved / "job.json").read_text())
    assert control["tenant_id"] == "globex"
    assert control["organization_moves"][0]["from"] == "acme"
    # the job's recorded paths followed it
    assert all(Path(p).is_relative_to(moved) and Path(p).exists()
               for p in control["source_files"])
    # …and so did its post-editing
    assert client.get(f"/pe/sessions/{sid}", auth=SAM).status_code == 404
    assert client.get(f"/pe/sessions/{sid}", auth=KIM).status_code == 200


def test_only_an_operator_lead_moves_projects(client):
    jid = _job(client, SAM)["job_id"]
    move = {"tenant_id": "globex"}
    assert client.post(f"/jobs/{jid}/organization", auth=SAM,
                       json=move).status_code == 403
    assert client.post(f"/jobs/{jid}/organization", auth=OLGA,
                       json=move).status_code == 403
    assert client.post(f"/jobs/{jid}/organization", auth=OSCAR,
                       json={"tenant_id": "linguists"}).status_code == 400
    assert client.post(f"/jobs/{jid}/organization", auth=CORA,
                       json=move).status_code == 404


def test_the_operator_restores_a_clients_deleted_project(client, tmp_path):
    jid = _job(client, SAM)["job_id"]
    assert client.delete(f"/jobs/{jid}", auth=OSCAR).status_code == 204
    [entry] = client.get("/trash", auth=OSCAR).json()
    assert entry["tenant_id"] == "acme"
    assert client.get("/trash", auth=KIM).json() == []
    r = client.post(f"/trash/{entry['id']}/restore", auth=OSCAR)
    assert r.status_code == 200, r.text
    assert _ids(client, "/jobs", SAM) == [jid]
    assert (tmp_path / "data" / "tenants" / "acme" / "jobs" / jid
            ).is_dir()


# ----------------------------------------------------------- contractors

@pytest.fixture
def assigned(client):
    """A Acme session split three ways: cora, carl and sam."""
    session = _session(client)
    r = _split(client, session["id"], "cora", "carl", "sam")
    assert r.status_code == 200, r.text
    parts = {a["assignee"]: a for a in r.json()}
    segments = client.get(f"/pe/sessions/{session['id']}/segments",
                          auth=OSCAR).json()["items"]
    by_part = {}
    for s in segments:
        by_part.setdefault(s["assignment_id"], []).append(s["id"])
    return {"session": session["id"], "parts": parts, "segments": by_part}


def test_a_contractor_sees_only_their_own_part(client, assigned):
    sid, parts = assigned["session"], assigned["parts"]
    mine = parts["cora"]["id"]
    [own] = assigned["segments"][mine]
    [other] = assigned["segments"][parts["carl"]["id"]]

    work = client.get("/pe/my-work", auth=CORA).json()
    assert [w["assignment"]["id"] for w in work] == [mine]
    assert work[0]["session"]["tenant_id"] == ""      # whose it is: hidden

    s = client.get(f"/pe/sessions/{sid}", auth=CORA).json()
    assert s["tenant_id"] == ""
    listed = client.get(f"/pe/sessions/{sid}/segments", auth=CORA).json()
    assert [x["id"] for x in listed["items"]] == [own]
    assert [a["id"] for a in client.get(
        f"/pe/sessions/{sid}/assignments", auth=CORA).json()] == [mine]

    assert client.get(f"/pe/segments/{own}", auth=CORA).status_code == 200
    assert client.get(f"/pe/segments/{other}", auth=CORA).status_code == 404
    seg = client.get(f"/pe/segments/{own}", auth=CORA).json()
    r = client.put(f"/pe/segments/{own}", auth=CORA, json={
        "target": "开始游戏", "status": "confirmed",
        "base_version": seg["version"]})
    assert r.status_code == 200, r.text
    assert client.put(f"/pe/segments/{other}", auth=CORA, json={
        "target": "x", "status": "confirmed",
        "base_version": 1}).status_code == 404
    assert client.post(f"/pe/assignments/{parts['carl']['id']}/submit",
                       auth=CORA).status_code == 404


def test_a_contractor_bulk_confirms_only_their_own(client, assigned):
    sid = assigned["session"]
    r = client.post(f"/pe/sessions/{sid}/bulk-confirm", auth=CORA,
                    json={"dry_run": True})
    assert r.status_code == 200, r.text
    preview = r.json()
    mine = set(assigned["segments"][assigned["parts"]["cora"]["id"]])
    touched = {int(k) for k in (preview.get("versions") or {})}
    assert touched <= mine


def test_a_contractor_raises_source_issues_on_their_own_part(client,
                                                              assigned):
    """A contractor may label a problem in the source of a segment they
    work on (#171) — and nothing more: not another part's segment, not
    the job's list of queries."""
    parts = assigned["parts"]
    [own] = assigned["segments"][parts["cora"]["id"]]
    [other] = assigned["segments"][parts["carl"]["id"]]
    body = {"category": "typo", "note": "typo?"}
    # reachable (a file session has no job, hence 409 — not 403/404)
    r = client.post(f"/pe/segments/{own}/source-issues", auth=CORA,
                    json=body)
    assert r.status_code == 409 and "no job" in r.json()["detail"]
    assert client.get(f"/pe/segments/{own}/source-issues",
                      auth=CORA).status_code == 409
    assert client.post(f"/pe/segments/{other}/source-issues", auth=CORA,
                       json=body).status_code == 404
    jid = _job(client, SAM)["job_id"]
    assert client.get(f"/jobs/{jid}/source-issues",
                      auth=CORA).status_code == 404


def test_a_contractor_reaches_nothing_else(client, assigned):
    """Walk every route: a contractor gets 403 or 404 everywhere except
    their allow-list (whose ids are checked by the tests above)."""
    jid = _job(client, SAM)["job_id"]
    ids = {"job_id": jid, "session_id": assigned["session"],
           "segment_id": assigned["segments"][
               assigned["parts"]["sam"]["id"]][0],
           "assignment_id": assigned["parts"]["sam"]["id"]}
    checked = 0
    for route in client.app.routes:
        if not isinstance(route, APIRoute):
            continue
        path = re.sub(r"{(\w+)(:\w+)?}",
                      lambda m: str(ids.get(m.group(1), "x")), route.path)
        for method in sorted(route.methods - {"HEAD"}):
            if ((method, route.path) in CONTRACTOR_ROUTES
                    or route.path in UNGUARDED):      # before sign-in
                continue
            r = client.request(method, path, auth=CORA)
            assert r.status_code in (403, 404), (method, route.path,
                                                 r.status_code, r.text[:200])
            checked += 1
    assert checked > 100


def test_a_contractor_is_never_a_lead(client, assigned):
    me = client.get("/auth/me", auth=CORA).json()
    assert me["role"] == "member" and me["tenant_kind"] == "contractor"
    people = client.get("/pe/people", auth=CORA).json()
    assert people["users"] == ["cora"] and people["lead"] is False


def test_only_orbit8_assigns_contractors(client):
    session = _session(client)
    # Acme's own lead: its own people only
    assert _split(client, session["id"], "cora", auth=SAM).status_code == 400
    assert _split(client, session["id"], "kim", auth=SAM).status_code == 400
    assert _split(client, session["id"], "sam", auth=SAM).status_code == 200
    # Orbit8: the client's people, its own staff and contractors
    people = client.get(f"/pe/people?session_id={session['id']}",
                        auth=OSCAR).json()
    assert set(people["users"]) == {"sam", "oscar", "olga", "cora", "carl"}
    assert people["contractors"] == ["carl", "cora"]
    assert "kim" not in people["users"]
    assert "cora" not in client.get(f"/pe/people?session_id={session['id']}",
                                    auth=SAM).json()["users"]
    assert client.get(f"/pe/people?session_id={session['id']}",
                      auth=KIM).status_code == 404


# ------------------------------------------------------------- managing

def test_the_default_organization_stays_the_operator(client):
    store = client.app.state.accounts
    with pytest.raises(AccountError):
        store.update_tenant("default", kind="client")
    assert store.update_tenant("acme", name="Acme Games")["name"] == \
        "Acme Games"


def test_the_cli_makes_each_kind(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ORBIT8_JOBS_ROOT", str(tmp_path / "jobs"))
    assert accounts_cli.main(["add-tenant", "crew", "--kind",
                              "contractor"]) == 0
    assert accounts_cli.main(["add-tenant", "studio"]) == 0
    assert accounts_cli.main(["update-tenant", "studio", "--name",
                              "Studio"]) == 0
    assert accounts_cli.main(["update-tenant", "default", "--kind",
                              "client"]) == 1
    accounts_cli.main(["list"])
    out = capsys.readouterr().out
    assert "crew  (crew, contractor" in out and "studio  (Studio, client" in out
    assert "default  (Orbit8, operator" in out


def test_an_older_database_gains_kinds(tmp_path):
    """Accounts made before kinds: default becomes the operator, the
    rest clients."""
    import sqlite3
    db = tmp_path / "accounts.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE tenants (id TEXT PRIMARY KEY, name TEXT NOT NULL,
            plan TEXT NOT NULL DEFAULT 'team', created_at TEXT NOT NULL);
        INSERT INTO tenants VALUES ('default', 'Default', 'team', 'x');
        INSERT INTO tenants VALUES ('acme', 'Acme', 'team', 'x');""")
    conn.commit()
    conn.close()
    store = AccountStore(db)
    assert store.tenant_kind("default") == "operator"
    assert store.tenant_kind("acme") == "client"


def test_a_contractor_raises_a_query_on_their_own_selection(client, assigned):
    """A dev query on a selection (#176) covers only the contractor's own
    segments: reachable on their session (a file session has no job, hence
    409), never on someone else's segments."""
    sid = assigned["session"]
    url = f"/pe/sessions/{sid}/source-issues"
    body = {"category": "typo", "question": "typo?"}
    own = assigned["segments"][assigned["parts"]["cora"]["id"]]
    r = client.post(url, auth=CORA, json={**body, "segment_ids": own})
    assert r.status_code == 409 and "no job" in r.json()["detail"]
