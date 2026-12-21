"""Limits for a public API: password guessing, floods and oversized bodies.

One ASGI middleware, `Gatekeeper`, runs before any route, in this order:

1. **Per-address request rate** (token bucket). Stops one address from
   flooding the agent, signed in or not.
2. **Sign-in, checked before the body is read.** FastAPI parses a
   multipart form *before* it runs route dependencies, so without this
   an anonymous client could make the server spool hundreds of MB to
   disk just to be told 401. The check itself is the `Authenticator`'s
   (auth.py: a session token or Basic, against the accounts); the
   Principal it finds is handed to the routes in `scope["state"]`.
3. **Failed sign-ins slow, then block** (`LoginGuard`). Five different
   wrong passwords from one address within 15 minutes lock it out for a
   minute; each further lock that day doubles, up to an hour. Twenty
   different wrong passwords for one account, from anywhere, lock that
   account for 15 minutes for every address that hasn't signed in to it
   successfully in the last day, so a spread-out attack can't lock the
   team out of its own account.
   The same wrong password sent again (an open tab still polling with an
   old password) counts once: guessing needs *different* passwords.
4. **AI-spending actions per user** (chat, runs, scripts, suggestions):
   a cap per minute, so a leaked password or a stuck client can't burn
   the model budget.
5. **Body size.** A declared Content-Length over the cap is refused
   before reading; a body without one is counted as it streams.

All state is in memory: the agent runs one process on one machine, and a
restart forgetting strikes is acceptable. The address is the
`Fly-Client-IP` header on Fly (the proxy sets it; the socket peer is the
proxy) or the socket peer elsewhere; `ORBIT8_CLIENT_IP_HEADER` overrides.

Every limit has an environment override (see docs/DEPLOY_FLY.md).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import math
import os
import re
import secrets
import threading
import time
import zipfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Deque, Dict, Optional, Tuple

from fastapi import HTTPException, status
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

log = logging.getLogger(__name__)

Clock = Callable[[], float]
MAX_TRACKED = 10_000          # addresses / accounts kept in memory per table


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _minutes(seconds: float) -> str:
    if seconds < 60:
        n = max(1, math.ceil(seconds))
        return f"{n} second{'s' if n != 1 else ''}"
    n = math.ceil(seconds / 60)
    return f"{n} minute{'s' if n != 1 else ''}"


def _bounded_set(table: dict, key, value) -> None:
    """Insert, dropping the oldest entries past MAX_TRACKED so a client
    inventing addresses or usernames can't grow memory without end."""
    table.pop(key, None)
    table[key] = value
    while len(table) > MAX_TRACKED:
        table.pop(next(iter(table)))


# ------------------------------------------------------------ sign-in

@dataclass
class _Strikes:
    fails: Deque[Tuple[float, bytes]] = field(default_factory=deque)
    locked_until: float = 0.0
    locks: int = 0                 # locks so far "today" (since last_lock-1d)
    last_lock: float = 0.0


@dataclass
class LoginPolicy:
    max_failures: int = 5          # different wrong passwords per address…
    window: float = 15 * 60        # …within this many seconds
    first_lock: float = 60         # then locked this long, doubling…
    max_lock: float = 60 * 60      # …up to this
    account_failures: int = 20     # per account, from any address
    account_lock: float = 15 * 60
    trusted_for: float = 24 * 60 * 60   # a good sign-in exempts its address

    @classmethod
    def from_env(cls) -> "LoginPolicy":
        d = cls()
        return cls(
            max_failures=_env_int("ORBIT8_LOGIN_MAX_FAILURES", d.max_failures),
            window=_env_int("ORBIT8_LOGIN_WINDOW_SECONDS", int(d.window)),
            first_lock=_env_int("ORBIT8_LOGIN_LOCK_SECONDS", int(d.first_lock)),
            max_lock=_env_int("ORBIT8_LOGIN_MAX_LOCK_SECONDS", int(d.max_lock)),
            account_failures=_env_int("ORBIT8_LOGIN_ACCOUNT_FAILURES",
                                      d.account_failures),
            account_lock=_env_int("ORBIT8_LOGIN_ACCOUNT_LOCK_SECONDS",
                                  int(d.account_lock)))


class LoginGuard:
    def __init__(self, policy: Optional[LoginPolicy] = None,
                 clock: Clock = time.monotonic):
        self.policy = policy or LoginPolicy()
        self.clock = clock
        self._key = secrets.token_bytes(32)   # per process; digests only
        self._ips: Dict[str, _Strikes] = {}
        self._accounts: Dict[str, _Strikes] = {}
        self._trusted: Dict[Tuple[str, str], float] = {}
        self._lock = threading.Lock()

    def _digest(self, user: str, password: str) -> bytes:
        """Recognise a repeated attempt without keeping the password."""
        return hmac.new(self._key, f"{user}\0{password}".encode(),
                        hashlib.sha256).digest()[:16]

    def retry_after(self, ip: str, user: str) -> Tuple[float, str]:
        """Seconds this address must wait before trying `user`, and why
        ("" when it may try now)."""
        now = self.clock()
        with self._lock:
            s = self._ips.get(ip)
            if s and s.locked_until > now:
                return s.locked_until - now, "address"
            a = self._accounts.get(user)
            if a and a.locked_until > now and not self._is_trusted(ip, user, now):
                return a.locked_until - now, "account"
        return 0.0, ""

    def _is_trusted(self, ip: str, user: str, now: float) -> bool:
        seen = self._trusted.get((ip, user))
        return seen is not None and now - seen < self.policy.trusted_for

    def succeeded(self, ip: str, user: str) -> None:
        now = self.clock()
        with self._lock:
            seen = self._trusted.get((ip, user))
            if seen is None or now - seen > 60:   # touch at most once a minute
                _bounded_set(self._trusted, (ip, user), now)

    def failed(self, ip: str, user: str, password: str) -> None:
        now, p = self.clock(), self.policy
        digest = self._digest(user, password)
        with self._lock:
            if self._strike(self._ips, ip, digest, now, p.max_failures):
                s = self._ips[ip]
                if now - s.last_lock > 24 * 60 * 60:
                    s.locks = 0
                duration = min(p.first_lock * 2 ** s.locks, p.max_lock)
                s.locks += 1
                s.last_lock, s.locked_until = now, now + duration
                log.warning("sign-in locked for address %s for %ds after %d "
                            "failed attempts (last as %r)", ip, duration,
                            p.max_failures, user)
            if self._strike(self._accounts, user, digest, now,
                            p.account_failures):
                a = self._accounts[user]
                a.last_lock, a.locked_until = now, now + p.account_lock
                log.warning("sign-in locked for account %r for %ds after %d "
                            "failed attempts", user, p.account_lock,
                            p.account_failures)
        log.info("failed sign-in as %r from %s", user, ip)

    def _strike(self, table: Dict[str, _Strikes], key: str, digest: bytes,
                now: float, limit: int) -> bool:
        """Record a failure; True when it reaches `limit` (and resets)."""
        s = table.get(key)
        if s is None:
            s = _Strikes()
            _bounded_set(table, key, s)
        while s.fails and now - s.fails[0][0] > self.policy.window:
            s.fails.popleft()
        if any(d == digest for _, d in s.fails):
            return False                      # the same wrong password again
        s.fails.append((now, digest))
        if len(s.fails) >= limit:
            s.fails.clear()
            return True
        return False


# ------------------------------------------------------------ rates

class TokenBucket:
    """`rate` requests a second, bursts up to `burst`, per key."""

    def __init__(self, rate: float, burst: float, clock: Clock = time.monotonic):
        self.rate, self.burst, self.clock = rate, burst, clock
        self._buckets: Dict[str, Tuple[float, float]] = {}
        self._lock = threading.Lock()

    def take(self, key: str) -> float:
        """0 when allowed; otherwise seconds until a token is free."""
        now = self.clock()
        with self._lock:
            tokens, last = self._buckets.get(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            if tokens < 1:
                self._buckets[key] = (tokens, now)
                return (1 - tokens) / self.rate
            _bounded_set(self._buckets, key, (tokens - 1, now))
            return 0.0


class SlidingWindow:
    """At most `limit` events per `window` seconds, per key."""

    def __init__(self, limit: int, window: float = 60,
                 clock: Clock = time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self._events: Dict[str, Deque[float]] = {}
        self._lock = threading.Lock()

    def take(self, key: str) -> float:
        now = self.clock()
        with self._lock:
            q = self._events.get(key)
            if q is None:
                q = deque()
                _bounded_set(self._events, key, q)
            while q and now - q[0] >= self.window:
                q.popleft()
            if len(q) >= self.limit:
                return self.window - (now - q[0])
            q.append(now)
            return 0.0


#: POST routes that call the model (or run AI-written code).
AI_ROUTES = re.compile(
    r"^/jobs$"
    r"|^/jobs/[^/]+/(chat|run|lqa/rerun|gaps/fix|source-analysis/reclassify"
    r"|sources/script|references/(glossary|tm)/script)$"
    r"|^/pe/segments/[^/]+/suggest$")


# ------------------------------------------------------------ uploads

def max_unpacked_bytes() -> int:
    return _env_int("ORBIT8_MAX_UNPACKED_BYTES", 1024 * 1024 * 1024)


def check_archive(path: Path) -> None:
    """Refuse a zip container (.zip, .xlsx, .docx…) that would unpack past
    the cap: a few MB that expands to many GB takes the one machine down
    when a parser loads it. Uses the sizes the archive declares; Python's
    zipfile never returns more than the declared size of a member."""
    try:
        if not zipfile.is_zipfile(path):
            return
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
    except (OSError, zipfile.BadZipFile):
        return                       # not readable as a zip: parsers decide
    limit = max_unpacked_bytes()
    if len(infos) > 20_000 or sum(i.file_size for i in infos) > limit:
        path.unlink(missing_ok=True)
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f"{path.name} unpacks to more than "
            f"{limit // (1024 * 1024)} MB; split it into smaller files")


# ------------------------------------------------------------ middleware

def client_ip(scope) -> str:
    header = os.environ.get("ORBIT8_CLIENT_IP_HEADER") or (
        "fly-client-ip" if os.environ.get("FLY_APP_NAME") else "")
    if header:
        want = header.lower().encode()
        for name, value in scope.get("headers") or []:
            if name == want:
                return value.decode("latin-1").split(",")[0].strip()
    client = scope.get("client")
    return client[0] if client else "unknown"


def _authorization(scope) -> str:
    for name, value in scope.get("headers") or []:
        if name == b"authorization":
            return value.decode("latin-1")
    return ""


class BodyTooLarge(Exception):
    pass


OPEN_PATHS = {"/health", "/docs", "/docs/oauth2-redirect", "/redoc",
              "/openapi.json"}
#: Reached without a credential, but still rate-limited: signing in.
#: The route checks the password through the same LoginGuard.
SIGN_IN_PATHS = {"/auth/login"}


class Gatekeeper:
    def __init__(self, app, *, auth,
                 rate: Optional[TokenBucket] = None,
                 ai: Optional[SlidingWindow] = None,
                 max_form_bytes: Optional[int] = None,
                 max_body_bytes: Optional[int] = None):
        self.app = app
        #: auth.Authenticator; `auth.enabled` False means no accounts.
        self.auth = auth
        # The rate limit protects a deployment; a credential-less local
        # run (dev, tests) has nothing to guess and one client.
        self.rate = rate if rate is not None else (
            TokenBucket(_env_int("ORBIT8_RATE_PER_SECOND", 30),
                        _env_int("ORBIT8_RATE_BURST", 300))
            if auth.enabled else None)
        self.ai = ai or SlidingWindow(_env_int("ORBIT8_AI_REQUESTS_PER_MINUTE",
                                               30))
        upload = _env_int("ORBIT8_MAX_UPLOAD_BYTES", 100 * 1024 * 1024)
        self.max_form = max_form_bytes or _env_int(
            "ORBIT8_MAX_REQUEST_BYTES", max(5 * upload, 500 * 1024 * 1024))
        self.max_body = max_body_bytes or _env_int("ORBIT8_MAX_JSON_BYTES",
                                                   10 * 1024 * 1024)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] == "OPTIONS":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if path in OPEN_PATHS:
            return await self.app(scope, receive, send)
        ip = client_ip(scope)

        if self.rate is not None:
            wait = self.rate.take(ip)
            if wait:
                return await self._refuse(scope, receive, send, 429,
                    "Too many requests from this address. Slow down and try "
                    f"again in {_minutes(wait)}.", wait)

        user = None
        if self.auth.enabled and path not in SIGN_IN_PATHS:
            # A password hash or a database read: off the event loop.
            principal, refusal = await run_in_threadpool(
                self.auth.authenticate, ip, _authorization(scope))
            if principal is None:
                return await JSONResponse(
                    {"detail": refusal.detail}, status_code=refusal.status,
                    headers=refusal.headers)(scope, receive, send)
            user = principal.username
            scope.setdefault("state", {})["orbit8_principal"] = principal

        if scope["method"] == "POST" and AI_ROUTES.match(path):
            wait = self.ai.take(user or ip)
            if wait:
                return await self._refuse(scope, receive, send, 429,
                    "Too many AI requests in the last minute. Try again in "
                    f"{_minutes(wait)}.", wait)

        return await self._limited(scope, receive, send)

    async def _limited(self, scope, receive, send):
        content_type = ""
        length = None
        for name, value in scope.get("headers") or []:
            if name == b"content-type":
                content_type = value.decode("latin-1").lower()
            elif name == b"content-length":
                try:
                    length = int(value)
                except ValueError:
                    length = None
        limit = (self.max_form if content_type.startswith("multipart/")
                 else self.max_body)
        if length is not None and length > limit:
            return await self._too_large(scope, receive, send, limit)

        seen = 0
        started = refused = False

        async def counted_receive():
            nonlocal seen, refused
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:
                    # Answer now: FastAPI turns any error raised while it
                    # parses a body into its own 400, which is dropped below.
                    if not started and not refused:
                        refused = True
                        await self._too_large(scope, receive, send, limit)
                    raise BodyTooLarge()
            return message

        async def tracked_send(message):
            nonlocal started
            if refused:
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counted_receive, tracked_send)
        except BodyTooLarge:
            pass

    async def _too_large(self, scope, receive, send, limit: int):
        await JSONResponse(
            {"detail": f"Request too large (limit {limit // (1024 * 1024)} MB)."},
            status_code=413, headers={"Connection": "close"})(scope, receive, send)

    async def _refuse(self, scope, receive, send, code: int, detail: str,
                      wait: float):
        await JSONResponse({"detail": detail}, status_code=code,
                           headers={"Retry-After": str(max(1, math.ceil(wait)))})(
            scope, receive, send)


def weak_passwords(users: Dict[str, str], minimum: int = 12) -> list:
    """Accounts whose password is short enough to guess within the lockout
    budget. Logged at startup, never printed with the password."""
    return sorted(u for u, p in users.items() if len(p) < minimum)
