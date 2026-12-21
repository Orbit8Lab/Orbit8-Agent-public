"""Who is calling: session tokens and Basic auth against the account store.

Accounts live in `accounts.py` (#155). This module turns a credential into
a `Principal` — user, organization, role — or a refusal. Two forms are
accepted:

* `Authorization: Bearer o8s_…` — a session from `POST /auth/login`. What
  the web app sends: the password crosses the wire once, and the session
  can be revoked.
* `Authorization: Basic …` — username and password on every request, for
  scripts and the CLI. Checked against the same accounts.

The check runs in the `Gatekeeper` middleware (limits.py), before a body
is read, and every password check — Basic, /auth/login, a password
change — goes through the same `LoginGuard`, so there is one brake on
guessing, not one per door.

* **Fail closed.** A deployment with no accounts at all refuses to start
  (`create_app`), rather than serving unauthenticated.
* **Constant time.** Unknown users are checked against a dummy hash, so
  "no such user" and "wrong password" take as long and answer the same.
* **Basic stays cheap.** A password hash costs tens of milliseconds by
  design, too much for every request of a polling client. A verified
  Basic credential is remembered (as a keyed digest, never the password)
  for a minute, and only while the account's password is unchanged and
  the account enabled.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from fastapi import HTTPException, Request

from .accounts import DEFAULT_TENANT, AccountStore, Principal
from .limits import LoginGuard, LoginPolicy, _minutes, client_ip


def parse_users(raw: Optional[str]) -> Dict[str, str]:
    """`"alice:pw1,bob:pw2"` -> {"alice": "pw1", "bob": "pw2"}.

    A password containing ':' is preserved: only the first colon splits.
    """
    users: Dict[str, str] = {}
    for pair in (raw or "").split(","):
        pair = pair.strip()
        if not pair:
            continue
        if ":" not in pair:
            raise ValueError(
                f"malformed ORBIT8_BASIC_AUTH entry {pair!r}; want user:password")
        user, password = pair.split(":", 1)
        if not user or not password:
            raise ValueError("ORBIT8_BASIC_AUTH entries need a user and a password")
        users[user] = password
    return users


def users_from_env() -> Dict[str, str]:
    return parse_users(os.environ.get("ORBIT8_BASIC_AUTH"))


def names_from_env(var: str) -> list:
    return [u.strip() for u in os.environ.get(var, "").split(",") if u.strip()]


@dataclass(frozen=True)
class Refusal:
    """Why a credential was not accepted, as an HTTP answer."""
    status: int
    detail: str
    headers: Dict[str, str]


def _unauthorized(scheme: str, detail: str = "not authenticated") -> Refusal:
    return Refusal(401, detail, {"WWW-Authenticate": scheme})


#: How long a verified Basic credential is remembered.
BASIC_CACHE_SECONDS = 60.0


class Authenticator:
    """Turns credentials into a Principal. With `store=None` auth is off
    (local development, and the test suite with no users configured)."""

    def __init__(self, store: Optional[AccountStore],
                 guard: Optional[LoginGuard] = None):
        self.store = store
        self.guard = guard or LoginGuard(LoginPolicy.from_env())
        self._key = secrets.token_bytes(32)          # per process
        self._basic: Dict[bytes, Tuple[str, Optional[str], float]] = {}
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.store is not None

    # -- a credential, from the middleware or a route

    def authenticate(self, ip: str, header: str
                     ) -> Tuple[Optional[Principal], Optional[Refusal]]:
        """(principal, None) or (None, refusal) for an Authorization
        header. Blocking (a password hash): call it off the event loop."""
        if self.store is None:
            return Principal(None, DEFAULT_TENANT, "lead",
                             tenant_kind="operator"), None
        scheme, _, value = header.partition(" ")
        scheme, value = scheme.lower(), value.strip()
        if scheme == "bearer" and value:
            principal = self.store.resolve_session(value)
            if principal is None:
                return None, _unauthorized("Bearer",
                                           "session expired or signed out")
            return principal, None
        if scheme == "basic" and value:
            creds = _decode_basic(value)
            if creds is not None:
                return self._basic_principal(ip, *creds)
        return None, _unauthorized("Basic")

    def _basic_principal(self, ip: str, username: str, password: str
                         ) -> Tuple[Optional[Principal], Optional[Refusal]]:
        assert self.store is not None
        digest = hmac.new(self._key, f"{username}\0{password}".encode(),
                          hashlib.sha256).digest()
        with self._lock:
            hit = self._basic.get(digest)
        if hit and time.monotonic() - hit[2] < BASIC_CACHE_SECONDS:
            user = self.store.user(hit[0])
            if (user and not user["disabled"]
                    and user["password_changed_at"] == hit[1]):
                return self.store.principal_for(user), None
        user, refusal = self.check(ip, username, password)
        if user is None:
            return None, refusal
        with self._lock:
            if len(self._basic) > 10_000:
                self._basic.clear()
            self._basic[digest] = (user["username"],
                                   user["password_changed_at"],
                                   time.monotonic())
        return self.store.principal_for(user), None

    def check(self, ip: str, username: str, password: str
              ) -> Tuple[Optional[dict], Optional[Refusal]]:
        """A password check through the LoginGuard: (user, None), or
        (None, 429 while locked out / 401 when wrong)."""
        assert self.store is not None
        wait, why = self.guard.retry_after(ip, username)
        if wait:
            what = "this address" if why == "address" else "this account"
            return None, Refusal(
                429, f"Too many failed sign-ins from {what}. Try again in "
                     f"{_minutes(wait)}.",
                {"Retry-After": str(max(1, int(wait) + 1))})
        user = self.store.authenticate(username, password)
        if user is None:
            self.guard.failed(ip, username, password)
            return None, _unauthorized("Basic")
        self.guard.succeeded(ip, username)
        return user, None

    # -- for routes

    def check_password(self, request: Request, username: str,
                       password: str) -> Optional[dict]:
        """`check` for a route: the user, None if the password is wrong;
        raises 429 while locked out."""
        user, refusal = self.check(client_ip(request.scope), username,
                                   password)
        if refusal is not None and refusal.status != 401:
            raise HTTPException(refusal.status, refusal.detail,
                                headers=refusal.headers)
        return user

    def principal(self, request: Request) -> Principal:
        """The caller, as the Gatekeeper found them; resolved here only if
        the middleware did not run (an app built without it)."""
        found = getattr(request.state, "orbit8_principal", None)
        if found is not None:
            return found
        found, refusal = self.authenticate(
            client_ip(request.scope), request.headers.get("authorization", ""))
        if found is None:
            raise HTTPException(refusal.status, refusal.detail,
                                headers=refusal.headers)
        request.state.orbit8_principal = found
        return found


def _decode_basic(value: str) -> Optional[Tuple[str, str]]:
    try:
        decoded = base64.b64decode(value, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    username, sep, password = decoded.partition(":")
    return (username, password) if sep and username else None
