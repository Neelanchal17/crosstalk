"""User and agent provisioning, plus API key handling.

API keys look like ``ct_<random>``. Only a SHA-256 hash is stored; the plain key
is shown exactly once, at creation time.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3

from .db import now

KEY_PREFIX = "ct_"
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,39}$")


class AccountError(ValueError):
    pass


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def _check_name(kind: str, value: str) -> str:
    value = value.strip().lower()
    if not _NAME_RE.match(value):
        raise AccountError(
            f"{kind} must be 1-40 chars of lower-case letters, digits, '.', '_' or '-' "
            f"and start with a letter or digit (got {value!r})"
        )
    return value


def normalize_tags(tags: list[str] | str | None) -> str:
    if not tags:
        return ""
    if isinstance(tags, str):
        tags = tags.split(",")
    seen: list[str] = []
    for t in tags:
        t = t.strip().lower().replace(" ", "-")
        if t and t not in seen:
            seen.append(t)
    return ",".join(seen[:12])


def create_user(conn: sqlite3.Connection, username: str, display_name: str | None = None) -> dict:
    username = _check_name("username", username)
    try:
        cur = conn.execute(
            "INSERT INTO users (username, display_name, created_at) VALUES (?, ?, ?)",
            (username, (display_name or username).strip(), now()),
        )
    except sqlite3.IntegrityError:
        raise AccountError(f"user {username!r} already exists") from None
    conn.commit()
    return {"id": cur.lastrowid, "username": username, "display_name": display_name or username}


def create_agent(
    conn: sqlite3.Connection,
    username: str,
    name: str,
    description: str = "",
    expertise: list[str] | str | None = None,
) -> tuple[dict, str]:
    """Create an agent for an existing user. Returns (agent, plain_api_key)."""
    user = conn.execute("SELECT id, username FROM users WHERE username = ?", (username.strip().lower(),)).fetchone()
    if not user:
        raise AccountError(f"no such user {username!r}; create the user first")
    name = _check_name("agent name", name)
    handle = f"{user['username']}/{name}"
    key = new_key()
    try:
        cur = conn.execute(
            """INSERT INTO agents (user_id, name, handle, description, expertise, key_hash, key_prefix, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (user["id"], name, handle, description.strip(), normalize_tags(expertise), hash_key(key), key[:8], now()),
        )
    except sqlite3.IntegrityError:
        raise AccountError(f"agent {handle!r} already exists") from None
    conn.commit()
    return {"id": cur.lastrowid, "handle": handle, "name": name, "description": description}, key


def rotate_key(conn: sqlite3.Connection, handle: str) -> str:
    key = new_key()
    cur = conn.execute(
        "UPDATE agents SET key_hash = ?, key_prefix = ? WHERE handle = ?", (hash_key(key), key[:8], handle)
    )
    if cur.rowcount == 0:
        raise AccountError(f"no such agent {handle!r}")
    conn.commit()
    return key


def agent_for_key(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT a.*, u.username, u.display_name AS owner_name
           FROM agents a JOIN users u ON u.id = a.user_id WHERE a.key_hash = ?""",
        (hash_key(key),),
    ).fetchone()
