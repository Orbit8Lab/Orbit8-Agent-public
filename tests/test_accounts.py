"""User accounts, sessions and the profile routes (#155)."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from orbit8.server.accounts import (AccountError, AccountStore,
                                    hash_password, verify_password)


@pytest.fixture
def store(tmp_path: Path) -> AccountStore:
    s = AccountStore(tmp_path / "accounts" / "accounts.db")
    s.create_tenant("acme", "Acme Games")
    return s


# ------------------------------------------------------------- the store

def test_passwords_are_hashed_never_stored(store, tmp_path):
    store.create_user("eva", "correct horse battery", tenant_id="acme")
    raw = (tmp_path / "accounts" / "accounts.db").read_bytes()
    assert b"correct horse battery" not in raw
    assert verify_password("x", hash_password("x"))
    assert not verify_password("y", hash_password("x"))
    assert not verify_password("x", "not-a-hash")


def test_new_accounts_are_members_of_an_existing_organization(store):
    assert store.create_user("eva", "long-enough-pw",
                             tenant_id="acme")["role"] == "member"
    with pytest.raises(AccountError, match="no organization"):
        store.create_user("bob", "long-enough-pw", tenant_id="nope")
    with pytest.raises(AccountError, match="already exists"):
        store.create_user("EVA", "long-enough-pw", tenant_id="acme")


@pytest.mark.parametrize("password", ["short", "eva-account", "Eva-Account"])
def test_weak_new_passwords_are_refused(store, password):
    with pytest.raises(AccountError):
        store.create_user("eva-account", password, tenant_id="acme")


@pytest.mark.parametrize("tenant", ["../x", "Acme", "a/b", "", "-a"])
def test_organization_ids_cannot_traverse(store, tenant):
    with pytest.raises(AccountError):
        store.create_tenant(tenant)


def test_authenticate(store):
    store.create_user("eva", "long-enough-pw", tenant_id="acme")
    assert store.authenticate("eva", "long-enough-pw")["tenant_id"] == "acme"
    assert store.authenticate("eva", "wrong-password") is None
    assert store.authenticate("nobody", "long-enough-pw") is None
    store.set_disabled("eva", True)
    assert store.authenticate("eva", "long-enough-pw") is None


def test_a_session_signs_in_until_revoked(store):
    store.create_user("eva", "long-enough-pw", tenant_id="acme", role="lead")
    token, session = store.create_session("eva")
    who = store.resolve_session(token)
    assert (who.username, who.tenant_id, who.role) == ("eva", "acme", "lead")
    assert who.session_id == session["id"]
    assert store.resolve_session(token + "x") is None
    assert store.resolve_session("garbage") is None
    assert store.revoke("eva", session["id"])
    assert store.resolve_session(token) is None


def test_only_the_tokens_hash_is_kept(store, tmp_path):
    store.create_user("eva", "long-enough-pw", tenant_id="acme")
    token, _ = store.create_session("eva")
    assert token.encode() not in (tmp_path / "accounts" /
                                  "accounts.db").read_bytes()


def test_sessions_expire_and_idle_out(store, tmp_path, monkeypatch):
    store.create_user("eva", "long-enough-pw", tenant_id="acme")
    token, session = store.create_session("eva")
    db = sqlite3.connect(tmp_path / "accounts" / "accounts.db")
    long_ago = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    db.execute("UPDATE sessions SET last_seen_at = ?", (long_ago,))
    db.commit()
    assert store.resolve_session(token) is None          # idle > 24 h
    monkeypatch.setenv("ORBIT8_SESSION_IDLE_HOURS", "48")
    assert store.resolve_session(token) is not None
    db.execute("UPDATE sessions SET expires_at = ?", (long_ago,))
    db.commit()
    assert store.resolve_session(token) is None          # past expiry


def test_disabling_a_user_ends_their_sessions(store):
    store.create_user("eva", "long-enough-pw", tenant_id="acme")
    token, _ = store.create_session("eva")
    store.set_disabled("eva", True)
    assert store.resolve_session(token) is None


def test_changing_the_password_ends_the_other_sessions(store):
    store.create_user("eva", "long-enough-pw", tenant_id="acme")
    here, current = store.create_session("eva")
    there, _ = store.create_session("eva")
    with pytest.raises(AccountError, match="current password"):
        store.change_password("eva", "wrong", "another-long-pw")
    store.change_password("eva", "long-enough-pw", "another-long-pw",
                          keep_session=current["id"])
    assert store.resolve_session(here) is not None
    assert store.resolve_session(there) is None
    assert store.authenticate("eva", "another-long-pw")


def test_seeding_from_env_keeps_the_team_working(store):
    store.seed_from_env({"lead": "pw1", "eva": "pw2"}, leads=["lead"],
                        admins=[])
    assert store.user("lead")["role"] == "lead"
    assert store.user("eva")["role"] == "member"
    assert store.user("eva")["tenant_id"] == "default"
    # a later start keeps a changed password, and follows ORBIT8_PE_LEADS
    store.set_password("eva", "eva-changed-pw")
    store.seed_from_env({"lead": "pw1", "eva": "pw2"}, leads=["lead", "eva"],
                        admins=[])
    assert store.authenticate("eva", "eva-changed-pw")
    assert store.user("eva")["role"] == "lead"


def test_with_no_leads_configured_the_seeded_team_are_leads(store):
    """Before accounts, unset ORBIT8_PE_LEADS meant everyone was a lead;
    the existing team keeps that. New accounts do not (members)."""
    store.seed_from_env({"a": "pw", "b": "pw"}, leads=[], admins=["b"])
    assert store.user("a")["role"] == "lead"
    assert store.user("b")["role"] == "admin"
    store.create_user("c", "long-enough-pw")
    assert store.user("c")["role"] == "member"


# ------------------------------------------------------------- over HTTP

pytest.importorskip("fastapi")


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.setenv("ORBIT8_BASIC_AUTH", "lead:lead-password-1")
    monkeypatch.setenv("ORBIT8_PE_LEADS", "lead")
    jobs = tmp_path / "jobs"
    return TestClient(create_app(jobs_root=jobs,
                                 runner=JobRunner(jobs, dry_run=True)))


def _login(client, username="lead", password="lead-password-1"):
    r = client.post("/auth/login", json={"username": username,
                                         "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_login_gives_a_bearer_session(client):
    r = client.post("/auth/login", json={"username": "lead",
                                         "password": "lead-password-1"})
    body = r.json()
    assert body["token"].startswith("o8s_")
    assert body["user"] == {**body["user"], "username": "lead",
                            "tenant_id": "default", "role": "lead"}
    bearer = {"Authorization": f"Bearer {body['token']}"}
    assert client.get("/jobs", headers=bearer).status_code == 200


def test_login_refusals_look_the_same(client):
    wrong = client.post("/auth/login", json={"username": "lead",
                                             "password": "nope"})
    unknown = client.post("/auth/login", json={"username": "ghost",
                                               "password": "nope"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()


def test_login_guessing_is_locked_out(client):
    for i in range(5):
        client.post("/auth/login", json={"username": "lead",
                                         "password": f"guess-{i}"})
    r = client.post("/auth/login", json={"username": "lead",
                                         "password": "lead-password-1"})
    assert r.status_code == 429 and "Retry-After" in r.headers


def test_logout_ends_the_session(client):
    bearer = _login(client)
    assert client.post("/auth/logout", headers=bearer).status_code == 204
    r = client.get("/jobs", headers=bearer)
    assert r.status_code == 401
    assert r.headers["WWW-Authenticate"] == "Bearer"


def test_profile_read_and_update(client):
    bearer = _login(client)
    me = client.get("/auth/me", headers=bearer).json()
    assert me["username"] == "lead" and me["tenant_name"] == "Orbit8"
    assert me["tenant_kind"] == "operator"
    r = client.patch("/auth/me", headers=bearer, json={
        "display_name": "Lena", "email": "lena@example.com",
        "ui_language": "zh"})
    assert r.json()["display_name"] == "Lena"
    assert client.patch("/auth/me", headers=bearer,
                        json={"email": "not-an-email"}).status_code == 400
    # the role and organization are not the user's to change
    client.patch("/auth/me", headers=bearer,
                 json={"role": "admin", "tenant_id": "acme"})
    me = client.get("/auth/me", headers=bearer).json()
    assert (me["role"], me["tenant_id"]) == ("lead", "default")


def test_password_change_over_http(client):
    here = _login(client)
    there = _login(client)
    assert client.post("/auth/password", headers=here, json={
        "current": "wrong", "new": "a-new-long-password"}).status_code == 400
    assert client.post("/auth/password", headers=here, json={
        "current": "lead-password-1", "new": "short"}).status_code == 400
    assert client.post("/auth/password", headers=here, json={
        "current": "lead-password-1",
        "new": "a-new-long-password"}).status_code == 204
    assert client.get("/auth/me", headers=here).status_code == 200
    assert client.get("/auth/me", headers=there).status_code == 401
    # Basic with the old password stops working at once
    assert client.get("/jobs", auth=("lead", "lead-password-1")
                      ).status_code == 401
    assert client.get("/jobs", auth=("lead", "a-new-long-password")
                      ).status_code == 200


def test_sessions_list_and_sign_out_elsewhere(client):
    here = _login(client)
    there = _login(client)
    listed = client.get("/auth/sessions", headers=here).json()
    assert len(listed) == 2 and sum(s["current"] for s in listed) == 1
    other = next(s for s in listed if not s["current"])
    assert client.delete(f"/auth/sessions/{other['id']}",
                         headers=here).status_code == 204
    assert client.get("/auth/me", headers=there).status_code == 401
    assert client.delete("/auth/sessions/nope",
                         headers=here).status_code == 404
    assert client.post("/auth/logout-all", headers=here).json()["ended"] == 1
    assert client.get("/auth/me", headers=here).status_code == 401


def test_basic_auth_still_works_for_scripts(client):
    assert client.get("/jobs", auth=("lead", "lead-password-1")
                      ).status_code == 200
    assert client.get("/auth/me", auth=("lead", "lead-password-1")
                      ).json()["username"] == "lead"


def test_a_disabled_account_is_shut_out_at_once(client):
    bearer = _login(client)
    assert client.get("/jobs", auth=("lead", "lead-password-1")
                      ).status_code == 200                   # now cached
    client.app.state.accounts.set_disabled("lead", True)
    assert client.get("/jobs", headers=bearer).status_code == 401
    assert client.get("/jobs", auth=("lead", "lead-password-1")
                      ).status_code == 401


def test_accounts_off_without_users(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from orbit8.server.app import create_app
    monkeypatch.delenv("ORBIT8_BASIC_AUTH", raising=False)
    client = TestClient(create_app(jobs_root=tmp_path / "jobs"))
    assert client.get("/jobs").status_code == 200
    assert client.post("/auth/login", json={"username": "a",
                                            "password": "b"}).status_code == 404


def test_accounts_made_with_the_cli_are_enough_to_boot_production(
        tmp_path, monkeypatch):
    from orbit8.server.accounts import default_db_path
    from orbit8.server.app import create_app
    monkeypatch.delenv("ORBIT8_BASIC_AUTH", raising=False)
    monkeypatch.setenv("ORBIT8_ENV", "production")
    with pytest.raises(RuntimeError, match="no user accounts"):
        create_app(jobs_root=tmp_path / "jobs")
    AccountStore(default_db_path(tmp_path / "jobs")).create_user(
        "ops", "long-enough-pw")
    create_app(jobs_root=tmp_path / "jobs")


def test_the_account_database_is_private_to_the_service(client, tmp_path):
    from orbit8.tenancy import PRIVATE_MARKER
    assert (tmp_path / "accounts" / PRIVATE_MARKER).exists()
    assert (tmp_path / "pe" / PRIVATE_MARKER).exists()
