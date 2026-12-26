"""``pnit adduser``."""

from __future__ import annotations

import argparse
import getpass
import sys

from pnitlib.accounts import MIN_PASSWORD, normalize_username, save_password
from pnitlib.migrations import connect


def cmd_adduser(args: argparse.Namespace) -> int:
    email = normalize_username(args.user)
    if not email:
        print(f"Not a valid username: {args.user!r}", file=sys.stderr)
        return 2
    password = getpass.getpass(f"Password for {email}: ")
    if len(password) < MIN_PASSWORD:
        print(f"Use at least {MIN_PASSWORD} characters.", file=sys.stderr)
        return 2
    if password != getpass.getpass("Repeat password: "):
        print("The passwords don't match.", file=sys.stderr)
        return 2
    conn = connect()
    existed = conn.execute("SELECT 1 FROM pnit_users WHERE email = ?", (email,)).fetchone() is not None
    save_password(conn, email, password)
    conn.close()
    print(f"{'Password reset (sessions ended)' if existed else 'Added'}: {email}")
    return 0
