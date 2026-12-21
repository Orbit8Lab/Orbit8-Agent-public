"""Manage accounts from a shell, until the admin console (#156) exists.

    python -m orbit8.server.accounts_cli add-tenant sologame --name "SoloGame"
    python -m orbit8.server.accounts_cli add-tenant linguists --kind contractor
    python -m orbit8.server.accounts_cli update-tenant sologame --name "Solo Game"
    python -m orbit8.server.accounts_cli add-user eva --tenant sologame --role lead
    python -m orbit8.server.accounts_cli list
    python -m orbit8.server.accounts_cli set-role eva member
    python -m orbit8.server.accounts_cli reset-password eva
    python -m orbit8.server.accounts_cli disable eva     (ends their sessions)
    python -m orbit8.server.accounts_cli enable eva

On Fly: `fly ssh console -C "python -m orbit8.server.accounts_cli list"`.
Kinds: `operator` sees every organization's projects (the `default`
organization, Orbit8, always is one); `client` (the default) sees its
own; `contractor` sees only post-editing work assigned to its users.

The database is the server's (`$ORBIT8_ACCOUNTS_DB`, else beside
`$ORBIT8_JOBS_ROOT`). Passwords are read from the terminal, never from
the command line, where they would sit in shell history.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

from .accounts import (KINDS, ROLES, AccountError, AccountStore, check_new_password,
                       default_db_path)


def _store() -> AccountStore:
    root = Path(os.environ.get("ORBIT8_JOBS_ROOT", "./jobs"))
    return AccountStore(default_db_path(root))


def _password(prompt: str = "Password: ") -> str:
    first = getpass.getpass(prompt)
    if getpass.getpass("Again: ") != first:
        raise AccountError("the two passwords differ")
    return first


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="accounts_cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("add-tenant", help="create an organization")
    t.add_argument("tenant_id")
    t.add_argument("--name", default="")
    t.add_argument("--plan", default="team")
    t.add_argument("--kind", default="client", choices=KINDS)
    ut = sub.add_parser("update-tenant", help="rename or change the kind")
    ut.add_argument("tenant_id")
    ut.add_argument("--name")
    ut.add_argument("--kind", choices=KINDS)
    u = sub.add_parser("add-user", help="create a user")
    u.add_argument("username")
    u.add_argument("--tenant", default="default")
    u.add_argument("--role", default="member", choices=ROLES)
    u.add_argument("--name", default="", help="display name")
    u.add_argument("--email", default="")
    sub.add_parser("list", help="every organization and user")
    r = sub.add_parser("set-role")
    r.add_argument("username")
    r.add_argument("role", choices=ROLES)
    for name in ("reset-password", "disable", "enable"):
        sub.add_parser(name).add_argument("username")
    args = parser.parse_args(argv)

    store = _store()
    try:
        if args.cmd == "add-tenant":
            store.create_tenant(args.tenant_id, args.name, args.plan,
                                kind=args.kind)
            print(f"{args.kind} organization {args.tenant_id} created")
        elif args.cmd == "update-tenant":
            t = store.update_tenant(args.tenant_id, name=args.name,
                                    kind=args.kind)
            print(f"{t['id']}: {t['name']} ({t['kind']})")
        elif args.cmd == "add-user":
            store.create_user(args.username, _password(), tenant_id=args.tenant,
                              role=args.role, display_name=args.name,
                              email=args.email)
            print(f"user {args.username} created in {args.tenant} "
                  f"as {args.role}")
        elif args.cmd == "list":
            for tenant in store.tenants():
                print(f"{tenant['id']}  ({tenant['name']}, {tenant['kind']}, "
                      f"{tenant['plan']})")
                for user in store.users(tenant["id"]):
                    flag = "  [disabled]" if user["disabled"] else ""
                    print(f"    {user['username']:<24} {user['role']:<7} "
                          f"last sign-in {user['last_login_at'] or 'never'}"
                          f"{flag}")
        elif args.cmd == "set-role":
            store.set_role(args.username, args.role)
            print(f"{args.username} is now {args.role}")
        elif args.cmd == "reset-password":
            new = _password("New password: ")
            check_new_password(new, args.username)
            store.set_password(args.username, new)
            print(f"password changed; {args.username}'s sessions are ended")
        elif args.cmd in ("disable", "enable"):
            store.set_disabled(args.username, args.cmd == "disable")
            print(f"{args.username} {args.cmd}d")
    except AccountError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
