"""User accounts, organizations and sign-in sessions (#155).

Replaces the shared `ORBIT8_BASIC_AUTH` list as the record of who may use
the service. One SQLite file, beside the jobs root by default (on Fly,
`/data/accounts/accounts.db`), in a folder marked private so the agent's
own file tools can never read it (marked by `create_app`).

What matters more than the mechanism:

* **The server decides the organization.** A user belongs to one tenant,
  set when the account is made. Requests never name their tenant; it is
  read from here (#154).
* **No plain-text secrets at rest.** Passwords are stored as scrypt
  hashes; session tokens as their SHA-256, so a copy of this file does
  not sign anyone in.
* **Sessions can be revoked.** A token is an opaque random string looked
  up on every request, not a signed claim, so signing out (or changing a
  password) ends it at once.
* **Roles fail closed.** A new account is a `member`. Only the accounts
  seeded from `ORBIT8_BASIC_AUTH` follow `ORBIT8_PE_LEADS`, which keeps
  the existing team's behaviour unchanged.
* **Three kinds of organization.** `operator` (Orbit8 itself, the
  `default` organization) sees every organization's projects and decides
  which client a project belongs to. A `client` (a studio) sees only its
  own. A `contractor` sees only the post-editing work assigned to its
  users by name, and never which client it is for. A contractor account
  is never a lead, whatever its role says.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional

ROLES = ("member", "lead", "admin")
KINDS = ("operator", "client", "contractor")
DEFAULT_TENANT = "default"

#: Tenant ids become folder names (tenants/<id>/jobs), so they are kept to
#: a shape that cannot traverse or collide with anything else.
TENANT_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
USERNAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]{0,63}$")
MIN_PASSWORD = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    plan        TEXT NOT NULL DEFAULT 'team',
    -- operator (sees everything) | client | contractor (assigned work only)
    kind        TEXT NOT NULL DEFAULT 'client',
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    username            TEXT PRIMARY KEY COLLATE NOCASE,
    tenant_id           TEXT NOT NULL REFERENCES tenants(id),
    role                TEXT NOT NULL DEFAULT 'member'
                        CHECK (role IN ('member', 'lead', 'admin')),
    display_name        TEXT NOT NULL DEFAULT '',
    email               TEXT NOT NULL DEFAULT '',
    ui_language         TEXT NOT NULL DEFAULT '',
    password_hash       TEXT NOT NULL,
    -- 'env': seeded from ORBIT8_BASIC_AUTH; 'cli': made by an operator.
    source              TEXT NOT NULL DEFAULT 'cli',
    disabled            INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    password_changed_at TEXT,
    last_login_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_users_tenant ON users(tenant_id);
CREATE TABLE IF NOT EXISTS sessions (
    id           TEXT PRIMARY KEY,
    token_hash   TEXT NOT NULL UNIQUE,
    username     TEXT NOT NULL COLLATE NOCASE
                 REFERENCES users(username) ON DELETE CASCADE,
    created_at   TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    user_agent   TEXT NOT NULL DEFAULT '',
    ip           TEXT NOT NULL DEFAULT '',
    revoked_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(username);
"""


class AccountError(ValueError):
    """A request about accounts that cannot be honoured, in plain words."""


@dataclass(frozen=True)
class Principal:
    """Who is calling, as the server knows them.

    `username` is None only when auth is off (local development and the
    test suite with no users configured); such a caller is a lead of the
    default tenant, as every caller was before accounts existed.
    """
    username: Optional[str]
    tenant_id: str
    role: str
    session_id: Optional[str] = None
    tenant_kind: str = "client"

    @property
    def is_operator(self) -> bool:
        """Orbit8's own staff: every organization's projects are theirs to
        see. Auth off (local development) counts as the operator."""
        return self.username is None or self.tenant_kind == "operator"

    @property
    def is_contractor(self) -> bool:
        return self.username is not None and self.tenant_kind == "contractor"

    @property
    def is_lead(self) -> bool:
        if self.is_contractor:
            return False
        return self.username is None or self.role in ("lead", "admin")

    def can_see(self, tenant_id: Optional[str]) -> bool:
        """May this caller see things owned by `tenant_id`? (Contractors
        are checked per assignment, not here: never by organization.)"""
        if self.is_contractor:
            return False
        return self.is_operator or (tenant_id or DEFAULT_TENANT) == self.tenant_id


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime) -> str:
    return when.isoformat(timespec="seconds")


# ------------------------------------------------------------- passwords

# scrypt from the standard library: memory-hard, no native dependency to
# ship. n=2**14, r=8 uses 16 MB per check, under OpenSSL's 32 MB default.
_N, _R, _P = 2 ** 14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                            n=_N, r=_R, p=_P, dklen=32)
    b64 = lambda b: base64.b64encode(b).decode("ascii")   # noqa: E731
    return f"scrypt${_N}${_R}${_P}${b64(salt)}${b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(password.encode("utf-8"),
                                salt=base64.b64decode(salt), n=int(n),
                                r=int(r), p=int(p), dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


#: Checked against when the username is unknown, so a wrong username takes
#: as long as a wrong password: no user enumeration by timing.
_DUMMY_HASH = hash_password(secrets.token_hex(16))


def check_new_password(password: str, username: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise AccountError(
            f"a password needs at least {MIN_PASSWORD} characters")
    if password.strip().lower() == username.strip().lower():
        raise AccountError("a password cannot be the username")


def _check_kind(kind: str) -> None:
    if kind not in KINDS:
        raise AccountError(f"kind must be one of {', '.join(KINDS)}")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ store

def default_db_path(jobs_root: Path) -> Path:
    """`$ORBIT8_ACCOUNTS_DB`, else `accounts/accounts.db` beside the jobs
    root (on Fly, /data/accounts/accounts.db)."""
    configured = os.environ.get("ORBIT8_ACCOUNTS_DB")
    return Path(configured) if configured else (
        Path(jobs_root).resolve().parent / "accounts" / "accounts.db")


class AccountStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            columns = {r["name"] for r in conn.execute(
                "PRAGMA table_info(tenants)")}
            if "kind" not in columns:
                # A database from before organization kinds: every
                # organization was a client of the default one.
                conn.execute("ALTER TABLE tenants ADD COLUMN kind TEXT NOT "
                             "NULL DEFAULT 'client'")
                conn.execute("UPDATE tenants SET kind = 'operator' "
                             "WHERE id = ?", (DEFAULT_TENANT,))
            # The default organization is the operator: the team that ran
            # every job before organizations existed.
            conn.execute(
                "INSERT OR IGNORE INTO tenants (id, name, plan, kind, "
                "created_at) VALUES (?, ?, 'team', 'operator', ?)",
                (DEFAULT_TENANT,
                 os.environ.get("ORBIT8_OPERATOR_NAME", "Orbit8"),
                 _iso(_now())))

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
        finally:
            conn.close()

    # -- tenants

    def create_tenant(self, tenant_id: str, name: str = "",
                      plan: str = "team", kind: str = "client") -> dict:
        if not TENANT_ID.match(tenant_id):
            raise AccountError(
                f"{tenant_id!r} is not a valid organization id (lowercase "
                f"letters, digits and '-', up to 63 characters)")
        _check_kind(kind)
        with self._connect() as conn:
            try:
                conn.execute(
                    "INSERT INTO tenants (id, name, plan, kind, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (tenant_id, name or tenant_id, plan, kind, _iso(_now())))
            except sqlite3.IntegrityError:
                raise AccountError(
                    f"organization {tenant_id!r} already exists") from None
        return self.tenant(tenant_id)

    def tenant(self, tenant_id: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tenants WHERE id = ?",
                               (tenant_id,)).fetchone()
        return dict(row) if row else None

    def tenants(self) -> List[dict]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM tenants ORDER BY id")]

    def tenant_kind(self, tenant_id: str) -> Optional[str]:
        tenant = self.tenant(tenant_id)
        return tenant["kind"] if tenant else None

    def update_tenant(self, tenant_id: str, *, name: Optional[str] = None,
                      kind: Optional[str] = None) -> dict:
        """Rename an organization or change its kind. The default
        organization stays the operator: it holds every job made before
        organizations existed, and someone has to see them."""
        if self.tenant(tenant_id) is None:
            raise AccountError(f"no organization {tenant_id!r}")
        if kind is not None:
            _check_kind(kind)
            if tenant_id == DEFAULT_TENANT and kind != "operator":
                raise AccountError(
                    "the default organization is always the operator")
        with self._connect() as conn:
            if name is not None and name.strip():
                conn.execute("UPDATE tenants SET name = ? WHERE id = ?",
                             (name.strip()[:80], tenant_id))
            if kind is not None:
                conn.execute("UPDATE tenants SET kind = ? WHERE id = ?",
                             (kind, tenant_id))
        return self.tenant(tenant_id)

    # -- users

    def create_user(self, username: str, password: str, *,
                    tenant_id: str = DEFAULT_TENANT, role: str = "member",
                    display_name: str = "", email: str = "",
                    source: str = "cli", check_password: bool = True) -> dict:
        if not USERNAME.match(username):
            raise AccountError(
                f"{username!r} is not a valid username (letters, digits and "
                f". _ @ + -, up to 64 characters)")
        if role not in ROLES:
            raise AccountError(f"role must be one of {', '.join(ROLES)}")
        if check_password:
            check_new_password(password, username)
        if self.tenant(tenant_id) is None:
            raise AccountError(f"no organization {tenant_id!r}")
        now = _iso(_now())
        with self._connect() as conn:
            try:
                conn.execute(
                    "INSERT INTO users (username, tenant_id, role, "
                    "display_name, email, password_hash, source, created_at, "
                    "password_changed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (username, tenant_id, role, display_name, email,
                     hash_password(password), source, now, now))
            except sqlite3.IntegrityError:
                raise AccountError(
                    f"user {username!r} already exists") from None
        return self.user(username)

    def user(self, username: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?",
                               (username,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out.pop("password_hash", None)
        out["disabled"] = bool(out["disabled"])
        return out

    def users(self, tenant_id: Optional[str] = None) -> List[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT username FROM users "
                + ("WHERE tenant_id = ? " if tenant_id else "")
                + "ORDER BY username",
                (tenant_id,) if tenant_id else ()).fetchall()
        return [self.user(r["username"]) for r in rows]

    def has_users(self) -> bool:
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() \
                is not None

    def role_of(self, username: str) -> Optional[str]:
        """The role of an enabled user, or None. A contractor's is always
        `member`: they work on what they are given, never assign it."""
        user = self.user(username)
        if not user or user["disabled"]:
            return None
        if self.tenant_kind(user["tenant_id"]) == "contractor":
            return "member"
        return user["role"]

    def principal_for(self, user: dict,
                      session_id: Optional[str] = None) -> Principal:
        return Principal(user["username"], user["tenant_id"], user["role"],
                         session_id=session_id,
                         tenant_kind=self.tenant_kind(user["tenant_id"])
                         or "client")

    def set_role(self, username: str, role: str) -> dict:
        if role not in ROLES:
            raise AccountError(f"role must be one of {', '.join(ROLES)}")
        with self._connect() as conn:
            if conn.execute("UPDATE users SET role = ? WHERE username = ?",
                            (role, username)).rowcount == 0:
                raise AccountError(f"no user {username!r}")
        return self.user(username)

    def set_disabled(self, username: str, disabled: bool) -> dict:
        with self._connect() as conn:
            if conn.execute("UPDATE users SET disabled = ? WHERE username = ?",
                            (int(disabled), username)).rowcount == 0:
                raise AccountError(f"no user {username!r}")
        if disabled:
            self.revoke_all(username)
        return self.user(username)

    def update_profile(self, username: str, *,
                       display_name: Optional[str] = None,
                       email: Optional[str] = None,
                       ui_language: Optional[str] = None) -> dict:
        fields: Dict[str, str] = {}
        if display_name is not None:
            fields["display_name"] = display_name.strip()[:80]
        if email is not None:
            email = email.strip()
            if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                raise AccountError(f"{email!r} is not an email address")
            fields["email"] = email[:254]
        if ui_language is not None:
            fields["ui_language"] = ui_language.strip()[:16]
        if fields:
            sets = ", ".join(f"{k} = ?" for k in fields)
            with self._connect() as conn:
                conn.execute(f"UPDATE users SET {sets} WHERE username = ?",
                             (*fields.values(), username))
        return self.user(username)

    def authenticate(self, username: str, password: str) -> Optional[dict]:
        """The user, if the password is right and the account enabled.
        Takes the same time whether or not the username exists."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT username, password_hash, disabled FROM users "
                "WHERE username = ?", (username,)).fetchone()
        ok = verify_password(password,
                             row["password_hash"] if row else _DUMMY_HASH)
        if row is None or not ok or row["disabled"]:
            return None
        return self.user(row["username"])

    def change_password(self, username: str, current: str, new: str, *,
                        keep_session: Optional[str] = None) -> None:
        """Change a password and end every other session of the user."""
        if self.authenticate(username, current) is None:
            raise AccountError("the current password is wrong")
        check_new_password(new, username)
        if current == new:
            raise AccountError("the new password is the same as the old one")
        self.set_password(username, new, keep_session=keep_session)

    def set_password(self, username: str, new: str, *,
                     keep_session: Optional[str] = None) -> None:
        with self._connect() as conn:
            if conn.execute(
                    "UPDATE users SET password_hash = ?, "
                    "password_changed_at = ? WHERE username = ?",
                    (hash_password(new), _iso(_now()),
                     username)).rowcount == 0:
                raise AccountError(f"no user {username!r}")
        self.revoke_all(username, except_session=keep_session)

    # -- sessions

    def create_session(self, username: str, *, user_agent: str = "",
                       ip: str = "") -> tuple[str, dict]:
        """Start a session. Returns (token, session); only the token's hash
        is stored, so the token is shown this once."""
        token = "o8s_" + secrets.token_urlsafe(32)
        session_id = secrets.token_hex(8)
        now = _now()
        days = float(os.environ.get("ORBIT8_SESSION_DAYS", "7"))
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO sessions (id, token_hash, username, created_at, "
                "last_seen_at, expires_at, user_agent, ip) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, _token_hash(token), username, _iso(now),
                 _iso(now), _iso(now + timedelta(days=days)),
                 user_agent[:200], ip[:64]))
            conn.execute("UPDATE users SET last_login_at = ? "
                         "WHERE username = ?", (_iso(now), username))
        return token, self._session(session_id)

    def resolve_session(self, token: str) -> Optional[Principal]:
        """The principal a token signs in, or None when the token is
        unknown, revoked, expired, idle too long, or its user disabled."""
        if not token.startswith("o8s_"):
            return None
        now = _now()
        idle = timedelta(hours=float(
            os.environ.get("ORBIT8_SESSION_IDLE_HOURS", "24")))
        with self._connect() as conn:
            row = conn.execute(
                "SELECT s.id, s.last_seen_at, s.expires_at, s.revoked_at, "
                "u.username, u.tenant_id, u.role, u.disabled, t.kind "
                "FROM sessions s JOIN users u ON u.username = s.username "
                "JOIN tenants t ON t.id = u.tenant_id "
                "WHERE s.token_hash = ?", (_token_hash(token),)).fetchone()
            if row is None or row["revoked_at"] or row["disabled"]:
                return None
            last_seen = datetime.fromisoformat(row["last_seen_at"])
            if (now >= datetime.fromisoformat(row["expires_at"])
                    or now - last_seen > idle):
                return None
            # At most one write a minute per session, not one per request.
            if now - last_seen > timedelta(minutes=1):
                conn.execute("UPDATE sessions SET last_seen_at = ? "
                             "WHERE id = ?", (_iso(now), row["id"]))
        return Principal(row["username"], row["tenant_id"], row["role"],
                         session_id=row["id"], tenant_kind=row["kind"])

    def _session(self, session_id: str) -> dict:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, username, created_at, last_seen_at, expires_at, "
                "user_agent, ip, revoked_at FROM sessions WHERE id = ?",
                (session_id,)).fetchone()
        return dict(row) if row else {}

    def sessions(self, username: str) -> List[dict]:
        """The user's live sessions, newest first."""
        now = _iso(_now())
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, created_at, last_seen_at, expires_at, "
                "user_agent, ip FROM sessions WHERE username = ? AND "
                "revoked_at IS NULL AND expires_at > ? "
                "ORDER BY last_seen_at DESC", (username, now)).fetchall()
        return [dict(r) for r in rows]

    def revoke(self, username: str, session_id: str) -> bool:
        """End one of the user's own sessions. False if it isn't theirs."""
        with self._connect() as conn:
            return conn.execute(
                "UPDATE sessions SET revoked_at = ? WHERE id = ? AND "
                "username = ? AND revoked_at IS NULL",
                (_iso(_now()), session_id, username)).rowcount > 0

    def revoke_all(self, username: str, *,
                   except_session: Optional[str] = None) -> int:
        with self._connect() as conn:
            return conn.execute(
                "UPDATE sessions SET revoked_at = ? WHERE username = ? AND "
                "revoked_at IS NULL AND id != ?",
                (_iso(_now()), username, except_session or "")).rowcount

    # -- the existing team

    def seed_from_env(self, users: Dict[str, str], leads: List[str],
                      admins: List[str]) -> None:
        """Make an account for each `ORBIT8_BASIC_AUTH` user that has none.

        Existing accounts keep their password (a user who changed it on
        the profile page is not reset by a restart), but env-seeded ones
        follow `ORBIT8_PE_LEADS` / `ORBIT8_ADMINS` on every start, so
        those variables keep meaning what they meant. With no leads
        configured every seeded user is a lead: that was the behaviour
        before accounts, and the team should not lose rights on upgrade.
        Accounts made any other way start as members.
        """
        for username, password in users.items():
            role = ("admin" if username in admins else
                    "lead" if not leads or username in leads else "member")
            existing = self.user(username)
            if existing is None:
                self.create_user(username, password, role=role,
                                 source="env", check_password=False)
            elif existing["source"] == "env" and existing["role"] != role:
                self.set_role(username, role)
