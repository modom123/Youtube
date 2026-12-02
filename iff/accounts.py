# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/accounts.py
# Created:  2026-12-02 01:35 UTC
# Updated:  2026-12-02 01:35 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  The standalone site's own sign-in accounts (admins + portfolio
#           managers) and the connected YouTube channel's OAuth tokens, both
#           stored in the investing ledger database (not Social Optimize's).
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

import re
from datetime import UTC, datetime

from werkzeug.security import check_password_hash, generate_password_hash

from iff.ledger import Ledger

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_login TEXT
);
CREATE TABLE IF NOT EXISTS youtube_channel (
    id INTEGER PRIMARY KEY CHECK (id = 1),     -- one channel per site
    channel_id TEXT, handle TEXT, title TEXT, subscribers INTEGER,
    access_token TEXT, refresh_token TEXT NOT NULL,
    connected_by TEXT, updated_at TEXT NOT NULL
);
"""

MIN_PASSWORD = 10
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class AccountError(ValueError):
    pass


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class User:
    """Flask-Login user object."""

    def __init__(self, row: dict):
        self._r = row

    is_authenticated = True
    is_active = True
    is_anonymous = False

    def get_id(self) -> str:
        return str(self._r["id"])

    @property
    def id(self) -> int:
        return self._r["id"]

    @property
    def email(self) -> str:
        return self._r["email"]

    @property
    def name(self) -> str:
        return self._r["name"]

    @property
    def is_admin(self) -> bool:
        return bool(self._r["is_admin"])


class Accounts:
    def __init__(self, ledger: Ledger | None = None):
        self.ledger = ledger or Ledger()
        with self.ledger._conn() as c:
            c.executescript(SCHEMA)

    # ── Users ────────────────────────────────────────────────────────────────
    def count(self) -> int:
        with self.ledger._conn() as c:
            return int(c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"])

    def create(self, email: str, name: str, password: str, is_admin: bool = False) -> User:
        email = (email or "").strip().lower()
        if not _EMAIL.match(email):
            raise AccountError("Enter a valid email address")
        if len(password or "") < MIN_PASSWORD:
            raise AccountError(f"Password must be at least {MIN_PASSWORD} characters")
        with self.ledger._conn() as c:
            if c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
                raise AccountError(f"An account for {email} already exists")
            cur = c.execute("INSERT INTO users(email,name,password_hash,is_admin,created_at) "
                            "VALUES (?,?,?,?,?)",
                            (email, (name or email.split("@")[0]).strip(),
                             generate_password_hash(password), int(bool(is_admin)), _now()))
            uid = cur.lastrowid
        return self.get(uid)

    def get(self, user_id) -> User | None:
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return None
        with self.ledger._conn() as c:
            r = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        return User(dict(r)) if r else None

    def by_email(self, email: str) -> dict | None:
        with self.ledger._conn() as c:
            r = c.execute("SELECT * FROM users WHERE email=?",
                          ((email or "").strip().lower(),)).fetchone()
        return dict(r) if r else None

    def authenticate(self, email: str, password: str) -> User | None:
        row = self.by_email(email)
        if not row or not check_password_hash(row["password_hash"], password or ""):
            return None
        with self.ledger._conn() as c:
            c.execute("UPDATE users SET last_login=? WHERE id=?", (_now(), row["id"]))
        return User(row)

    def list(self) -> list[dict]:
        with self.ledger._conn() as c:
            return [{k: r[k] for k in ("id", "email", "name", "is_admin", "created_at",
                                       "last_login")}
                    for r in c.execute("SELECT * FROM users ORDER BY is_admin DESC, email")]

    def set_password(self, email: str, password: str) -> None:
        if len(password or "") < MIN_PASSWORD:
            raise AccountError(f"Password must be at least {MIN_PASSWORD} characters")
        with self.ledger._conn() as c:
            cur = c.execute("UPDATE users SET password_hash=? WHERE email=?",
                            (generate_password_hash(password), (email or "").strip().lower()))
        if not cur.rowcount:
            raise AccountError(f"No account for {email}")

    def set_admin(self, email: str, is_admin: bool) -> None:
        email = (email or "").strip().lower()
        if not is_admin and self._is_last_admin(email):
            raise AccountError("Can't remove the last admin")
        with self.ledger._conn() as c:
            c.execute("UPDATE users SET is_admin=? WHERE email=?", (int(bool(is_admin)), email))

    def delete(self, email: str) -> None:
        email = (email or "").strip().lower()
        if self._is_last_admin(email):
            raise AccountError("Can't delete the last admin")
        with self.ledger._conn() as c:
            c.execute("DELETE FROM users WHERE email=?", (email,))

    def _is_last_admin(self, email: str) -> bool:
        with self.ledger._conn() as c:
            admins = [r["email"] for r in c.execute("SELECT email FROM users WHERE is_admin=1")]
        return admins == [email]

    # ── YouTube channel tokens ───────────────────────────────────────────────
    def save_channel(self, *, channel_id: str, handle: str, title: str, subscribers: int,
                     access_token: str, refresh_token: str, connected_by: str) -> None:
        if not refresh_token:
            existing = self.channel()
            refresh_token = (existing or {}).get("refresh_token") or ""
        if not refresh_token:
            raise AccountError("Google did not return a refresh token — disconnect the app in "
                               "your Google account permissions and connect again")
        with self.ledger._conn() as c:
            c.execute("INSERT OR REPLACE INTO youtube_channel VALUES (1,?,?,?,?,?,?,?,?)",
                      (channel_id, handle, title, int(subscribers or 0), access_token,
                       refresh_token, connected_by, _now()))

    def channel(self) -> dict | None:
        with self.ledger._conn() as c:
            r = c.execute("SELECT * FROM youtube_channel WHERE id=1").fetchone()
        return dict(r) if r else None

    def disconnect_channel(self) -> None:
        with self.ledger._conn() as c:
            c.execute("DELETE FROM youtube_channel")
