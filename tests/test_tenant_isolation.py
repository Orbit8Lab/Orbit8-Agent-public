"""Organizations cannot see or touch each other's work (#154).

Two client organizations, acme and globex, on one server. The guarantee is
structural — every route with a job, session, segment or assignment in its
path answers 404 for another organization's — so the main test walks
every route the app has, rather than a hand-made list a new route could
be missing from.
"""
from __future__ import annotations

import io
import re
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.routing import APIRoute                 # noqa: E402
from fastapi.testclient import TestClient            # noqa: E402

from orbit8.server.accounts import AccountStore, default_db_path   # noqa: E402
from orbit8.server.app import OWNED_PATH_PARAMS, create_app        # noqa: E402
from orbit8.server.runner import JobRunner                         # noqa: E402
from orbit8.tenancy import TenantError, resolve_read, resolve_write  # noqa: E402

ALICE = ("alice", "alice-password-1")      # acme lead
AMY = ("amy", "amy-password-12")           # acme member
GINA = ("gina", "gina-password-1")         # globex lead

#: Path parameters that are not ids of something an organization owns, and
#: why they need no check of their own. A new kind of id must be added
#: here or to OWNED_PATH_PARAMS: the test below refuses an unknown one.
SCOPED_ELSEWHERE = {
    "stage", "name", "n", "bucket", "gate", "rid", "iid",   # inside a job
    "flag_id",                     # in the job's own glossary_flags.json
    "template_id", "entry_id",     # looked up in the caller's own library/trash
    "sid",                         # /auth/sessions: only the caller's own
}

PO = ('msgid ""\nmsgstr ""\n"Language: zh\\n"\n'
      '"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
      'msgctxt "K1"\nmsgid "Start Game"\nmsgstr "开始"\n\n'
      'msgctxt "K2"\nmsgid "Quit"\nmsgstr ""\n')


@pytest.fixture
def server(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ORBIT8_BASIC_AUTH", raising=False)
    monkeypatch.delenv("ORBIT8_PE_LEADS", raising=False)
    jobs = tmp_path / "data" / "jobs"
    store = AccountStore(default_db_path(jobs))
    store.create_tenant("acme")
    store.create_tenant("globex")
    store.create_user(*ALICE, tenant_id="acme", role="lead")
    store.create_user(*AMY, tenant_id="acme", role="member")
    store.create_user(*GINA, tenant_id="globex", role="lead")
    client = TestClient(create_app(jobs_root=jobs,
                                   runner=JobRunner(jobs, dry_run=True)))
    return client, tmp_path / "data"


def _job(client, auth, job_id=None, **form):
    data = {"game": "G", "source_lang": "en", "target_locales": "zh",
            "autostart": "false", **form}
    if job_id:
        data["job_id"] = job_id
    r = client.post("/jobs", auth=auth, data=data, files={
        "file": ("s.json", io.BytesIO(b'{"K1": "Start Game"}'))})
    assert r.status_code == 201, r.text
    return r.json()


def _owned_ids(client):
    """One of each owned thing, all acme's."""
    job = _job(client, ALICE)
    session = client.post("/pe/sessions/import", auth=ALICE, data={
        "locale": "zh", "source_lang": "en"},
        files={"file": ("g.po", io.BytesIO(PO.encode()))}).json()
    segments = client.get(f"/pe/sessions/{session['id']}/segments",
                          auth=ALICE).json()["items"]
    store = client.app.state.pe_store
    [assignment] = store.create_assignments(session["id"], [{
        "name": "Part 1", "assignee": "amy", "reviewer": "alice",
        "segment_ids": [segments[0]["id"]]}], by="alice")
    return {"job_id": job["job_id"], "session_id": session["id"],
            "segment_id": segments[0]["id"], "assignment_id": assignment["id"]}


def _routes(app):
    for route in app.routes:
        if isinstance(route, APIRoute):
            yield route, set(re.findall(r"{(\w+)", route.path))


def test_every_path_parameter_is_accounted_for(server):
    client, _ = server
    unknown = {(p, r.path) for r, params in _routes(client.app)
               for p in params - OWNED_PATH_PARAMS - SCOPED_ELSEWHERE}
    assert not unknown, (
        "a route takes an id the tenant guard does not know; add it to "
        "OWNED_PATH_PARAMS (and tenant_guard) or to SCOPED_ELSEWHERE with "
        f"a reason: {sorted(unknown)}")


def test_every_owned_route_is_404_for_another_organization(server):
    client, _ = server
    ids = _owned_ids(client)
    checked = 0
    for route, params in _routes(client.app):
        if not params & OWNED_PATH_PARAMS:
            continue
        path = re.sub(r"{(\w+)(:\w+)?}",
                      lambda m: str(ids.get(m.group(1), "x")), route.path)
        for method in sorted(route.methods - {"HEAD"}):
            r = client.request(method, path, auth=GINA)
            assert r.status_code == 404, (method, route.path, r.status_code,
                                          r.text[:200])
            checked += 1
    assert checked > 90                    # the walk really covered the app

    # …and the same things are there for their owner, so the 404s above are
    # the guard, not a broken fixture.
    assert client.get(f"/jobs/{ids['job_id']}", auth=ALICE).status_code == 200
    assert client.get(f"/pe/sessions/{ids['session_id']}",
                      auth=ALICE).status_code == 200
    assert client.get(f"/pe/segments/{ids['segment_id']}",
                      auth=ALICE).status_code == 200
    assert client.patch(f"/pe/assignments/{ids['assignment_id']}",
                        auth=ALICE, json={}).status_code != 404


def test_another_organizations_job_reads_like_a_missing_one(server):
    """Same status, same words: ids cannot be probed."""
    client, _ = server
    jid = _job(client, ALICE)["job_id"]
    theirs = client.get(f"/jobs/{jid}", auth=GINA)
    missing = client.get("/jobs/job-that-never-was", auth=GINA)
    assert theirs.status_code == missing.status_code == 404
    assert theirs.json()["detail"] == f"no such job: {jid}"


def test_a_job_belongs_to_the_caller_whatever_the_form_says(server):
    client, data = server
    job = _job(client, GINA, tenant_id="acme")
    assert job["tenant_id"] == "globex"
    assert (data / "tenants" / "globex" / "jobs" / job["job_id"]).is_dir()
    assert client.get(f"/jobs/{job['job_id']}", auth=ALICE).status_code == 404


def test_each_organization_lists_only_its_own_jobs(server):
    client, _ = server
    a = _job(client, ALICE)["job_id"]
    g = _job(client, GINA)["job_id"]
    assert [j["job_id"] for j in client.get("/jobs", auth=ALICE).json()] == [a]
    assert [j["job_id"] for j in client.get(
        "/jobs", auth=GINA, params={"tenant_id": "acme"}).json()] == [g]


def test_job_ids_are_unique_across_organizations(server):
    """The runner finds a job by id alone, so two organizations can't hold
    the same id; the refusal says no more than 'taken'."""
    client, _ = server
    _job(client, ALICE, job_id="job-shared")
    r = client.post("/jobs", auth=GINA, data={
        "game": "G", "source_lang": "en", "target_locales": "zh",
        "job_id": "job-shared", "autostart": "false"},
        files={"file": ("s.json", io.BytesIO(b"{}"))})
    assert r.status_code == 409


def test_post_editing_lists_and_people_stay_inside_the_organization(server):
    client, _ = server
    ids = _owned_ids(client)
    mine = client.get("/pe/sessions?kind=file", auth=ALICE).json()
    assert [s["id"] for s in mine] == [ids["session_id"]]
    assert client.get("/pe/sessions?kind=file", auth=GINA).json() == []
    people = client.get("/pe/people", auth=ALICE).json()
    assert people["users"] == ["alice", "amy"] and people["leads"] == ["alice"]
    assert client.get("/pe/people", auth=GINA).json()["users"] == ["gina"]


def test_roles_fail_closed(server):
    """A member is not a lead, with or without ORBIT8_PE_LEADS."""
    client, _ = server
    jid = _job(client, ALICE)["job_id"]
    assert client.delete(f"/jobs/{jid}", auth=AMY).status_code == 403
    assert client.get("/pe/people", auth=AMY).json()["lead"] is False
    assert client.delete(f"/jobs/{jid}", auth=ALICE).status_code == 204


def test_trash_templates_and_unmet_are_per_organization(server):
    client, _ = server
    jid = _job(client, ALICE)["job_id"]
    client.delete(f"/jobs/{jid}", auth=ALICE)
    [entry] = client.get("/trash", auth=ALICE).json()
    assert client.get("/trash", auth=GINA).json() == []
    assert client.post(f"/trash/{entry['id']}/restore",
                       auth=GINA).status_code == 404
    assert client.get("/templates", auth=GINA).json()["tenant_id"] == "globex"
    assert client.get("/unmet", auth=GINA).json()["entries"] == []


# ----------------------------------------------- the agent's file tools

def test_the_agents_reads_stop_at_the_service_and_other_organizations(server):
    """The default organization's project is the whole volume (/data), so
    'inside my project' is not enough: the account and post-editing
    databases, and every other organization's folder, are refused."""
    client, data = server
    _job(client, GINA)                      # globex now has a folder
    for path in (data / "accounts" / "accounts.db", data / "pe" / "pe.db",
                 data / "tenants" / "globex" / "jobs"):
        assert path.exists(), path
        with pytest.raises(TenantError):
            resolve_read(str(path), project_root=data, tenant_id="default")
        with pytest.raises(TenantError):
            resolve_write(str(path / "x.txt") if path.is_dir() else str(path),
                          project_root=data, tenant_id="default")
    # globex's own agent: its project is its folder; acme's is a sibling
    # it cannot confirm as its own
    globex = data / "tenants" / "globex"
    assert resolve_read("jobs", project_root=globex, tenant_id="globex")
    _job(client, ALICE)
    with pytest.raises(TenantError):
        resolve_read(str(data / "tenants" / "acme" / "jobs"),
                     project_root=globex, tenant_id="globex")


def test_a_foreign_job_folder_in_a_shared_root_is_refused(tmp_path):
    """Jobs made before #154 all sit in the default root; one marked as
    another organization's is not readable from a default job."""
    import json
    project = tmp_path / "data"
    for jid, tenant in (("mine", "default"), ("theirs", "acme")):
        (project / "jobs" / jid).mkdir(parents=True)
        (project / "jobs" / jid / "job.json").write_text(
            json.dumps({"tenant_id": tenant}))
    assert resolve_read("jobs/mine/job.json", project_root=project,
                        tenant_id="default")
    with pytest.raises(TenantError, match="another organization"):
        resolve_read("jobs/theirs/job.json", project_root=project,
                     tenant_id="default")
    with pytest.raises(TenantError):
        resolve_write("jobs/theirs/notes.txt", project_root=project,
                      tenant_id="default")
