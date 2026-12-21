"""Limits on the public API: password guessing, floods, oversized bodies.

The cases are what an attacker (or a stuck client) would do: guess many
passwords from one address, spread guesses across addresses, keep an old
password polling, send a huge body before signing in, hammer the API, or
upload a small file that unpacks to gigabytes.
"""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi import HTTPException                     # noqa: E402
from fastapi.testclient import TestClient            # noqa: E402

from orbit8.server import limits                      # noqa: E402
from orbit8.server.app import create_app              # noqa: E402
from orbit8.server.limits import (LoginGuard, LoginPolicy,  # noqa: E402
                                  SlidingWindow, TokenBucket)
from orbit8.server.runner import JobRunner            # noqa: E402

GOOD = ("alice", "correct-horse-battery")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def make_client(tmp_path: Path, monkeypatch):
    def make(**env) -> TestClient:
        monkeypatch.setenv("ORBIT8_BASIC_AUTH",
                           "alice:correct-horse-battery,bob:another-long-one")
        monkeypatch.setenv("ORBIT8_CLIENT_IP_HEADER", "x-test-ip")
        for k, v in env.items():
            monkeypatch.setenv(k, str(v))
        runner = JobRunner(tmp_path / "jobs", dry_run=True)
        return TestClient(create_app(jobs_root=tmp_path / "jobs", runner=runner))
    return make


def ip(addr: str) -> dict:
    return {"x-test-ip": addr}


# ------------------------------------------------------------ the guard

def test_five_different_wrong_passwords_lock_the_address_and_locks_double():
    clock = Clock()
    guard = LoginGuard(LoginPolicy(), clock)
    for n in range(5):
        assert guard.retry_after("1.1.1.1", "alice") == (0.0, "")
        guard.failed("1.1.1.1", "alice", f"guess{n}")
    wait, why = guard.retry_after("1.1.1.1", "alice")
    assert why == "address" and wait == pytest.approx(60)
    assert guard.retry_after("2.2.2.2", "alice") == (0.0, "")   # others fine

    clock.now += 61
    assert guard.retry_after("1.1.1.1", "alice") == (0.0, "")
    for n in range(5):
        guard.failed("1.1.1.1", "alice", f"again{n}")
    assert guard.retry_after("1.1.1.1", "alice")[0] == pytest.approx(120)


def test_the_same_wrong_password_again_counts_once():
    """An open tab polling with an old password is not a guesser."""
    guard = LoginGuard(LoginPolicy(), Clock())
    for _ in range(50):
        guard.failed("1.1.1.1", "alice", "last-months-password")
    assert guard.retry_after("1.1.1.1", "alice") == (0.0, "")


def test_failures_older_than_the_window_are_forgotten():
    clock = Clock()
    guard = LoginGuard(LoginPolicy(), clock)
    for n in range(4):
        guard.failed("1.1.1.1", "alice", f"g{n}")
    clock.now += 16 * 60
    guard.failed("1.1.1.1", "alice", "g-late")
    assert guard.retry_after("1.1.1.1", "alice") == (0.0, "")


def test_a_spread_out_attack_locks_the_account_but_not_its_known_addresses():
    clock = Clock()
    guard = LoginGuard(LoginPolicy(), clock)
    guard.succeeded("10.0.0.1", "alice")              # the team's office
    for n in range(20):
        guard.failed(f"203.0.113.{n}", "alice", f"guess{n}")
    wait, why = guard.retry_after("198.51.100.7", "alice")
    assert why == "account" and wait == pytest.approx(15 * 60)
    assert guard.retry_after("10.0.0.1", "alice") == (0.0, "")
    assert guard.retry_after("198.51.100.7", "bob") == (0.0, "")


def test_tables_stay_bounded(monkeypatch):
    monkeypatch.setattr(limits, "MAX_TRACKED", 50)
    guard = LoginGuard(LoginPolicy(), Clock())
    for n in range(500):
        guard.failed(f"ip{n}", f"user{n}", "x")
    assert len(guard._ips) <= 50 and len(guard._accounts) <= 50


def test_token_bucket_and_sliding_window():
    clock = Clock()
    bucket = TokenBucket(rate=1, burst=3, clock=clock)
    assert [bucket.take("a") for _ in range(3)] == [0, 0, 0]
    assert bucket.take("a") == pytest.approx(1)
    assert bucket.take("b") == 0
    clock.now += 1
    assert bucket.take("a") == 0

    window = SlidingWindow(limit=2, window=60, clock=clock)
    assert window.take("u") == 0 and window.take("u") == 0
    assert window.take("u") == pytest.approx(60)
    clock.now += 60
    assert window.take("u") == 0


# ------------------------------------------------------------ through the API

def test_guessing_over_http_ends_in_429_even_for_the_right_password(make_client):
    client = make_client()
    for n in range(5):
        r = client.get("/jobs", auth=("alice", f"guess{n}"), headers=ip("9.9.9.9"))
        assert r.status_code == 401
    r = client.get("/jobs", auth=GOOD, headers=ip("9.9.9.9"))
    assert r.status_code == 429
    assert "Too many failed sign-ins from this address" in r.json()["detail"]
    assert int(r.headers["Retry-After"]) == 60
    assert client.get("/jobs", auth=GOOD, headers=ip("8.8.8.8")).status_code == 200


def test_unknown_user_and_wrong_password_look_the_same(make_client):
    client = make_client()
    a = client.get("/jobs", auth=("nobody", "x"), headers=ip("1.0.0.1"))
    b = client.get("/jobs", auth=("alice", "x"), headers=ip("1.0.0.2"))
    assert a.status_code == b.status_code == 401 and a.json() == b.json()


def test_refusals_carry_cors_headers_so_the_browser_can_read_them(make_client):
    client = make_client()
    origin = {"Origin": "http://localhost:3000"}
    r = client.get("/jobs", headers={**origin, **ip("1.2.3.4")})
    assert r.status_code == 401
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"


def test_a_huge_upload_is_refused_before_sign_in_reads_it(make_client):
    client = make_client(ORBIT8_MAX_REQUEST_BYTES=1024)
    body = b"x" * 4096
    headers = {"content-type": "multipart/form-data; boundary=b", **ip("1.1.1.1")}
    assert client.post("/jobs", content=body, headers=headers).status_code == 401
    r = client.post("/jobs", content=body, headers=headers, auth=GOOD)
    assert r.status_code == 413 and "limit" in r.json()["detail"]


def test_a_body_without_a_length_is_counted_as_it_streams(make_client):
    client = make_client(ORBIT8_MAX_REQUEST_BYTES=1024)

    def chunks():                                     # no Content-Length
        yield b"--b\r\nContent-Disposition: form-data; name=game\r\n\r\n"
        for _ in range(8):
            yield b"x" * 512

    r = client.post("/jobs", content=chunks(), auth=GOOD,
                    headers={"content-type": "multipart/form-data; boundary=b",
                             **ip("1.1.1.1")})
    assert r.status_code == 413


def test_one_address_flooding_gets_429(make_client):
    client = make_client(ORBIT8_RATE_PER_SECOND=1, ORBIT8_RATE_BURST=3)
    codes = [client.get("/jobs", auth=GOOD, headers=ip("5.5.5.5")).status_code
             for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    assert client.get("/jobs", auth=GOOD, headers=ip("6.6.6.6")).status_code == 200
    assert client.get("/health", headers=ip("5.5.5.5")).status_code == 200


def test_ai_actions_are_capped_per_user(make_client):
    client = make_client(ORBIT8_AI_REQUESTS_PER_MINUTE=2)
    codes = [client.post("/jobs/missing/run", auth=GOOD,
                         headers=ip("7.7.7.7")).status_code for _ in range(3)]
    assert codes[:2] != [429, 429] and codes[2] == 429
    # a different user has their own budget; non-AI routes are not counted
    assert client.post("/jobs/missing/run", auth=("bob", "another-long-one"),
                       headers=ip("7.7.7.7")).status_code != 429
    assert client.get("/jobs", auth=GOOD, headers=ip("7.7.7.7")).status_code == 200


def test_fly_client_ip_is_the_address_on_fly(monkeypatch):
    monkeypatch.delenv("ORBIT8_CLIENT_IP_HEADER", raising=False)
    scope = {"headers": [(b"fly-client-ip", b"203.0.113.9")],
             "client": ("172.16.0.1", 1234)}
    assert limits.client_ip(scope) == "172.16.0.1"
    monkeypatch.setenv("FLY_APP_NAME", "orbit8-agent")
    assert limits.client_ip(scope) == "203.0.113.9"


# ------------------------------------------------------------ archives

def _zip_with(size: int, path: Path) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", b"0" * size)
    return path


def test_an_archive_that_unpacks_past_the_cap_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("ORBIT8_MAX_UNPACKED_BYTES", str(1024 * 1024))
    small = _zip_with(1000, tmp_path / "ok.xlsx")
    limits.check_archive(small)
    assert small.exists()
    bomb = _zip_with(2 * 1024 * 1024, tmp_path / "bomb.xlsx")
    assert bomb.stat().st_size < 50_000               # tiny on the wire
    with pytest.raises(HTTPException) as err:
        limits.check_archive(bomb)
    assert err.value.status_code == 413 and not bomb.exists()
    plain = tmp_path / "strings.csv"
    plain.write_text("a,b\n")
    limits.check_archive(plain)                       # not a zip: untouched


def test_an_uploaded_bomb_is_refused_at_job_creation(make_client, monkeypatch, tmp_path):
    client = make_client(ORBIT8_MAX_UNPACKED_BYTES=1024 * 1024)
    bomb = _zip_with(2 * 1024 * 1024, tmp_path / "strings.xlsx").read_bytes()
    r = client.post("/jobs", auth=GOOD, headers=ip("1.1.1.1"),
                    files={"file": ("strings.xlsx", io.BytesIO(bomb))},
                    data={"game": "Demo", "source_lang": "zh",
                          "target_locales": "en"})
    assert r.status_code == 413 and "unpacks to more than" in r.json()["detail"]


def test_short_passwords_are_named_not_shown():
    assert limits.weak_passwords({"a": "short", "b": "a-long-passphrase"}) == ["a"]
