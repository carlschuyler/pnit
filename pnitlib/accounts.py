"""Accounts: register an email, follow the emailed link, choose a password. Re-registering an
existing email sends the same link, which resets the password."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import smtplib
import ssl
import time
from email.message import EmailMessage

from pnitlib.api_shapes import GuestLogin, UserRole
from pnitlib.db import DB, STORY_TABLES
from pnitlib.moods import available_features, give_default_features, give_starter_mood, personal_feed_key, refresh_source_counts, user_features, user_moods
from pnitlib.news import LATEST_NEWS

MIN_PASSWORD = 4
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_SCRYPT = {"n": 2**14, "r": 8, "p": 1}


def normalize_email(s: str) -> str:
    """Lower-cased address, or "" if it doesn't look like one."""
    s = s.strip().lower()
    return s if len(s) <= 254 and _EMAIL_RE.fullmatch(s) else ""


def normalize_username(s: str) -> str:
    """Lower-cased user name (an email or anything else), or "" if blank or too long."""
    s = s.strip().lower()
    return s if len(s) <= 254 else ""


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    return f"scrypt${salt.hex()}${hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT).hex()}"


def check_password(password: str, stored: str) -> bool:
    algo, _, rest = stored.partition("$")
    salt, _, digest = rest.partition("$")
    if algo != "scrypt" or not digest:
        return False
    got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), **_SCRYPT).hex()
    return hmac.compare_digest(got, digest)


# Checked when the email is unknown, so a miss costs the same time as a wrong password.
_DUMMY_HASH = hash_password("")


def send_link_email(to: str, link: str) -> None:
    """Email a set-password link over SMTP (STARTTLS)."""
    host = os.environ["SMTP_HOST"]
    msg = EmailMessage()
    msg["Subject"] = "Your Snooooze sign-in link"
    msg["From"] = os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER", "")
    msg["To"] = to
    msg.set_content(
        f"Open this link within an hour to choose your Snooooze password:\n\n{link}\n\n"
        "If you didn't ask for this, ignore this email.\n"
    )
    with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", "587")), timeout=20) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        if os.environ.get("SMTP_USER"):
            smtp.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
        smtp.send_message(msg)


def auth_page(title: str, body: str) -> bytes:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Snooooze · {title}</title>
<link rel="stylesheet" href="/ui/common.css">
<link rel="icon" href="/ui/favicon.png">
<link rel="apple-touch-icon" href="/ui/apple-touch-icon.png">
</head>
<body>
<main class="auth">
  <h1>Snooooze</h1>
  <h2>{title}</h2>
  {body}
</main>
</body>
</html>
""".encode()


def _form(action: str, fields: str, submit: str, error: str = "") -> str:
    err = f'<p class="error">{html.escape(error)}</p>' if error else ""
    return f'{err}<form method="post" action="{action}">{fields}<button class="btn" type="submit">{submit}</button></form>'


ABOUT_LINK = '<p class="stat"><a href="/about">About</a></p>'


def login_page(error: str = "", email: str = "", registration: bool = False) -> bytes:
    fields = (
        f'<label>Email or username <input name="email" value="{html.escape(email)}" autocomplete="username" required autofocus></label>'
        '<label>Password <input type="password" name="password" autocomplete="current-password" required></label>'
    )
    links = '<p class="stat"><a href="/register">Register</a> · <a href="/register">Forgot password?</a></p>' if registration else ""
    return auth_page("Sign in", _form("/login", fields, "Sign in", error) + links + ABOUT_LINK)


def guest_name_page(ticket: str, error: str = "", name: str = "") -> bytes:
    """Asks a guest's name, and says what a guest account is; ticket (issue_guest_ticket) goes back with it."""
    note = (
        '<p class="stat">As a guest you get an account of your own for one day: the moods, preferences and likes'
        " you set are yours alone, not shared with other guests. After 24 hours you're signed out and"
        " everything you set is deleted; signing out deletes it at once. Personal Sources aren't available to guests.</p>"
    )
    fields = (
        f'<input type="hidden" name="ticket" value="{html.escape(ticket)}">'
        f'<label>Your name <input name="name" value="{html.escape(name)}" maxlength="{MAX_GUEST_NAME}" required autofocus></label>'
    )
    return auth_page("Log in as Guest", note + _form("/login/guest", fields, "Log in as Guest", error) + ABOUT_LINK)


def guest_refused_page(return_url: str = "") -> bytes:
    """A guest link or form that's expired, used or not valid; return_url: a link back to where guests come from."""
    back = f'<p class="stat"><a href="{html.escape(return_url)}">Go back</a></p>' if return_url else ""
    return auth_page("Guest link expired", "<p>This guest link has expired or isn't valid. Please follow the link again.</p>" + back)


def register_page(error: str = "") -> bytes:
    fields = '<label>Email <input type="email" name="email" autocomplete="email" required autofocus></label>'
    note = "<p class=\"stat\">We'll email you a link to choose your password. Already registered? This resets it.</p>"
    return auth_page("Register", note + _form("/register", fields, "Send link", error) + '<p class="stat"><a href="/login">Sign in</a></p>')


def set_password_page(token: str, email: str, error: str = "") -> bytes:
    fields = (
        f'<input type="hidden" name="token" value="{html.escape(token)}">'
        f'<p>{html.escape(email)}</p>'
        f'<label>Password <input type="password" name="password" minlength="{MIN_PASSWORD}" autocomplete="new-password" required autofocus></label>'
        '<label>Repeat password <input type="password" name="password2" autocomplete="new-password" required></label>'
    )
    return auth_page("Choose a password", _form("/verify", fields, "Save and sign in", error))


def message_page(title: str, text: str) -> bytes:
    return auth_page(title, f'<p>{html.escape(text)}</p><p class="stat"><a href="/login">Sign in</a> · <a href="/register">Register</a></p>')


LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
SESSION_COOKIE = "pnit_session"
SESSION_TTL = 30 * 86400
LINK_TTL = 3600
LINK_COOLDOWN = 60
ACTIVITY_STEP = 60  # last_active is updated at most this often (seconds), not on every request
MAX_FORM_BYTES = 65536


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_link_token(conn: DB, email: str) -> str | None:
    """New set-password token for email, or None if one was sent within LINK_COOLDOWN."""
    now = int(time.time())
    conn.execute("DELETE FROM pnit_tokens WHERE expires_at < ?", (now,))
    if conn.execute("SELECT 1 FROM pnit_tokens WHERE email = ? AND created_at > ?", (email, now - LINK_COOLDOWN)).fetchone():
        conn.commit()
        return None
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO pnit_tokens (digest, email, created_at, expires_at) VALUES (?, ?, ?, ?)",
        (_digest(token), email, now, now + LINK_TTL),
    )
    conn.commit()
    return token


def token_email(conn: DB, token: str) -> str:
    """Email an unexpired link token belongs to, or ""."""
    r = conn.execute(
        "SELECT email FROM pnit_tokens WHERE digest = ? AND expires_at >= ?", (_digest(token), int(time.time()))
    ).fetchone()
    return r["email"] if r else ""


def set_password(conn: DB, token: str, password: str) -> str:
    """Consume a link token and set (or reset) its email's password. Returns the
    email, or "" if the token is invalid. Ends that email's other links and sessions."""
    email = token_email(conn, token)
    if email:
        save_password(conn, email, password)
    return email


def save_password(conn: DB, email: str, password: str) -> None:
    """Create the user or replace their password; ends their links and sessions. A new user, or
    one without any mood (added before moods), gets the starter mood (see give_starter_mood)."""
    new = not conn.execute("SELECT 1 FROM pnit_users WHERE email = ?", (email,)).fetchone()
    conn.execute("DELETE FROM pnit_tokens WHERE email = ?", (email,))
    conn.execute("DELETE FROM pnit_sessions WHERE email = ?", (email,))
    conn.execute(
        "INSERT INTO pnit_users (email, password_hash, created_at) VALUES (?, ?, ?)"
        " ON CONFLICT (email) DO UPDATE SET password_hash = excluded.password_hash",
        (email, hash_password(password), int(time.time())),
    )
    if new:  # announcements are of what changed for those already here
        conn.execute("UPDATE pnit_users SET news_seen = ? WHERE email = ?", (LATEST_NEWS, email))
    conn.commit()
    if new:
        give_default_features(conn, email)
    if new or not user_moods(conn, email):
        give_starter_mood(conn, email)


MAX_GUEST_NAME = 100
GUEST_TTL = 86400  # seconds a guest account and its session last


def create_guest(conn: DB, name: str, now: int) -> str:
    """A new guest account, its own for GUEST_TTL (pnit_users.guest_until; then delete_expired_guests deletes
    it), shown as name (pnit_users.guest_name). Its username is made up; its password is random and never told:
    it's reached only through a guest link (guest_token_claims)."""
    while True:
        username = f"guest-{secrets.token_hex(6)}"
        if not conn.execute("SELECT 1 FROM pnit_users WHERE email = ?", (username,)).fetchone():
            break
    save_password(conn, username, secrets.token_urlsafe(32))
    conn.execute("UPDATE pnit_users SET guest_until = ?, guest_name = ? WHERE email = ?", (now + GUEST_TTL, name, username))
    conn.commit()
    return username


def is_guest(conn: DB, username: str) -> bool:
    r = conn.execute("SELECT guest_until FROM pnit_users WHERE email = ?", (username,)).fetchone() if username else None
    return bool(r and r["guest_until"])


def shown_name(conn: DB, username: str) -> str:
    """Who is signed in, as the header shows it: a guest's chosen name, else the username."""
    r = conn.execute("SELECT guest_name FROM pnit_users WHERE email = ?", (username,)).fetchone() if username else None
    return (r and r["guest_name"]) or username


# Rows of a user's own (by username, or email in the account tables); audit logs (pnit_fetches,
# pnit_fetch_requests, pnit_guest_logins) are kept.
_USER_TABLES = (
    "pnit_user_languages", "pnit_user_likes", "pnit_user_features", "pnit_user_sources", "pnit_user_feeds",
    "pnit_user_connectors", "pnit_personas", "pnit_persona_languages", "pnit_persona_sources", "pnit_persona_features",
    "pnit_rules", "pnit_rule_literals", "pnit_rule_features", "pnit_user_paid", "pnit_starters_given", "pnit_watches",
    "pnit_feature_news", "pnit_user_source_labels",
)


def delete_user(conn: DB, username: str) -> None:
    """Delete a user and everything of theirs: their rows, their personal feeds' status, and the stories only
    they see (with those stories' rows). Doesn't commit."""
    feed_keys = [personal_feed_key(username, r["url"]) for r in
                 conn.execute("SELECT url FROM pnit_user_feeds WHERE username = ?", (username,)).fetchall()]
    for table in ("pnit_feed_status", "pnit_feed_sizes"):
        for key in feed_keys:
            conn.execute(f"DELETE FROM {table} WHERE feed = ?", (key,))
    if conn.execute("SELECT 1 FROM pnit_documents WHERE owner = ?", (username,)).fetchone():
        for table in STORY_TABLES:
            conn.execute(f"DELETE FROM {table} WHERE story IN (SELECT id FROM pnit_documents WHERE owner = ?)", (username,))
        conn.execute("DELETE FROM pnit_documents WHERE owner = ?", (username,))
        refresh_source_counts(conn)
    for table in _USER_TABLES:
        conn.execute(f"DELETE FROM {table} WHERE username = ?", (username,))
    for table in ("pnit_tokens", "pnit_sessions", "pnit_users"):
        conn.execute(f"DELETE FROM {table} WHERE email = ?", (username,))


def delete_expired_guests(conn: DB, now: int) -> int:
    """Delete the guest accounts past their day (and all theirs); how many."""
    expired = [r["email"] for r in conn.execute(
        "SELECT email FROM pnit_users WHERE guest_until > 0 AND guest_until < ?", (now,)).fetchall()]
    for username in expired:
        delete_user(conn, username)
    conn.commit()
    return len(expired)


GUEST_TOKEN_SKEW = 10  # seconds a guest token is still taken after its exp, for clocks that differ
GUEST_TICKET_TTL = 600  # seconds to give a name, once a guest token is taken


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def guest_token_claims(secret: str, token: str, now: int) -> tuple[str, int] | None:
    """(nonce, exp) of a guest token ("<payload>.<sig>": payload base64url JSON {"exp", "nonce"}, sig base64url
    HMAC-SHA256 of the payload's text keyed by secret's UTF-8), if it's signed by secret and not expired at now
    (allowing GUEST_TOKEN_SKEW); else None, malformed ones included. Never, without a secret. Whether its nonce
    was used before is use_guest_token's."""
    payload, dot, sig = token.partition(".")
    if not secret or not dot:
        return None
    want = _b64url(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(want.encode(), sig.encode()):  # the encoded strings: decoding would drop sig's spare bits
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except ValueError:
        return None
    exp, nonce = (claims.get("exp"), claims.get("nonce")) if isinstance(claims, dict) else (None, None)
    if not isinstance(exp, int) or isinstance(exp, bool) or not isinstance(nonce, str) or not nonce:
        return None
    return (nonce, exp) if now <= exp + GUEST_TOKEN_SKEW else None


def use_guest_token(conn: DB, nonce: str, exp: int, now: int) -> bool:
    """Record a guest token's nonce as used; False if it was already. Kept until the token can't be taken anyway."""
    conn.execute("DELETE FROM pnit_guest_nonces WHERE expires_at < ?", (now,))
    if conn.execute("SELECT 1 FROM pnit_guest_nonces WHERE nonce = ?", (nonce,)).fetchone():
        conn.commit()
        return False
    try:
        conn.execute("INSERT INTO pnit_guest_nonces (nonce, expires_at) VALUES (?, ?)", (nonce, exp + GUEST_TOKEN_SKEW))
        conn.commit()
    except Exception:  # the primary key: another request took it meanwhile
        conn.rollback()
        return False
    return True


def issue_guest_ticket(conn: DB, now: int) -> str:
    """A one-time ticket, good for GUEST_TICKET_TTL, for the guest name form (only its digest is stored)."""
    ticket = secrets.token_urlsafe(32)
    conn.execute("DELETE FROM pnit_guest_tickets WHERE expires_at < ?", (now,))
    conn.execute("INSERT INTO pnit_guest_tickets (digest, expires_at) VALUES (?, ?)", (_digest(ticket), now + GUEST_TICKET_TTL))
    conn.commit()
    return ticket


def guest_ticket_ok(conn: DB, ticket: str, now: int) -> bool:
    """Whether ticket is unused and unexpired, without using it."""
    return conn.execute("SELECT 1 FROM pnit_guest_tickets WHERE digest = ? AND expires_at >= ?", (_digest(ticket), now)).fetchone() is not None


def use_guest_ticket(conn: DB, ticket: str, now: int) -> bool:
    """Use up a guest ticket: True once, if it's unused and unexpired."""
    used = conn.execute("DELETE FROM pnit_guest_tickets WHERE digest = ? AND expires_at >= ?", (_digest(ticket), now)).rowcount == 1
    conn.commit()
    return used


def log_guest(conn: DB, name: str, username: str, now: int) -> None:
    """Record that someone giving this name signed in as a guest, with the account made for them (the Admin page lists them)."""
    conn.execute("INSERT INTO pnit_guest_logins (name, signed_in_at, username) VALUES (?, ?, ?)", (name, now, username))
    conn.commit()


def guest_logins(conn: DB, limit: int = 500) -> list[GuestLogin]:
    """The latest guest sign-ins, newest first."""
    return [{"name": r["name"], "signed_in_at": r["signed_in_at"], "username": r["username"]} for r in conn.execute(
        "SELECT name, signed_in_at, username FROM pnit_guest_logins ORDER BY signed_in_at DESC LIMIT ?", (limit,)).fetchall()]


def authenticate(conn: DB, email: str, password: str) -> bool:
    r = conn.execute("SELECT password_hash FROM pnit_users WHERE email = ?", (email,)).fetchone()
    ok = check_password(password, r["password_hash"] if r else _DUMMY_HASH)
    return ok and r is not None


def create_session(conn: DB, email: str, ttl: int = SESSION_TTL) -> str:
    now = int(time.time())
    token = secrets.token_urlsafe(32)
    conn.execute("DELETE FROM pnit_sessions WHERE expires_at < ?", (now,))
    conn.execute("INSERT INTO pnit_sessions (digest, email, expires_at) VALUES (?, ?, ?)", (_digest(token), email, now + ttl))
    conn.commit()
    return token


def session_email(conn: DB, token: str) -> str:
    r = conn.execute(
        "SELECT email FROM pnit_sessions WHERE digest = ? AND expires_at >= ?", (_digest(token), int(time.time()))
    ).fetchone()
    return r["email"] if r else ""


def touch_activity(conn: DB, email: str) -> None:
    """Record that email is using the app now (pnit_users.last_active), at most every ACTIVITY_STEP seconds."""
    now = int(time.time())
    conn.execute("UPDATE pnit_users SET last_active = ? WHERE email = ? AND last_active < ?", (now, email, now - ACTIVITY_STEP))
    conn.commit()


def end_session(conn: DB, token: str) -> None:
    conn.execute("DELETE FROM pnit_sessions WHERE digest = ?", (_digest(token),))
    conn.commit()


def user_roles(conn: DB) -> list[UserRole]:
    """Every user, their role, last activity and Optional Features, by username."""
    return [{"username": r["email"], "role": "admin" if r["admin"] else "guest" if r["guest_until"] else "user",
             "last_active": r["last_active"], "features": user_features(conn, r["email"]),
             "flags": available_features(True), "available": [f["name"] for f in available_features(bool(r["admin"]))]}
            for r in conn.execute("SELECT email, admin, guest_until, last_active FROM pnit_users ORDER BY email").fetchall()]
