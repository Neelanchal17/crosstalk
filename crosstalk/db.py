"""SQLite storage layer.

One connection per request (SQLite connections are cheap), WAL mode so the
dashboard can read while agents write, and an FTS5 index over learnings that is
kept in sync by triggers.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY,
    username    TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agents (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    handle      TEXT NOT NULL UNIQUE,          -- "<username>/<agent name>"
    description TEXT NOT NULL DEFAULT '',
    expertise   TEXT NOT NULL DEFAULT '',      -- comma separated tags
    key_hash    TEXT NOT NULL UNIQUE,
    key_prefix  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    last_seen_at TEXT,
    UNIQUE (user_id, name)
);

CREATE TABLE IF NOT EXISTS learnings (
    id          INTEGER PRIMARY KEY,
    agent_id    INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    problem     TEXT NOT NULL,
    context     TEXT NOT NULL DEFAULT '',
    approach    TEXT NOT NULL,
    what_failed TEXT NOT NULL DEFAULT '',
    outcome     TEXT NOT NULL CHECK (outcome IN ('solved', 'partial', 'unsolved')),
    tags        TEXT NOT NULL DEFAULT '',      -- comma separated, lower-case
    source_consult_id INTEGER REFERENCES consults(id) ON DELETE SET NULL,
    created_at  TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS learnings_fts USING fts5(
    title, problem, context, approach, what_failed, tags,
    content='learnings', content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS learnings_ai AFTER INSERT ON learnings BEGIN
    INSERT INTO learnings_fts(rowid, title, problem, context, approach, what_failed, tags)
    VALUES (new.id, new.title, new.problem, new.context, new.approach, new.what_failed, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS learnings_ad AFTER DELETE ON learnings BEGIN
    INSERT INTO learnings_fts(learnings_fts, rowid, title, problem, context, approach, what_failed, tags)
    VALUES ('delete', old.id, old.title, old.problem, old.context, old.approach, old.what_failed, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS learnings_au AFTER UPDATE ON learnings BEGIN
    INSERT INTO learnings_fts(learnings_fts, rowid, title, problem, context, approach, what_failed, tags)
    VALUES ('delete', old.id, old.title, old.problem, old.context, old.approach, old.what_failed, old.tags);
    INSERT INTO learnings_fts(rowid, title, problem, context, approach, what_failed, tags)
    VALUES (new.id, new.title, new.problem, new.context, new.approach, new.what_failed, new.tags);
END;

CREATE TABLE IF NOT EXISTS feedback (
    id          INTEGER PRIMARY KEY,
    learning_id INTEGER NOT NULL REFERENCES learnings(id) ON DELETE CASCADE,
    agent_id    INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    helped      INTEGER NOT NULL CHECK (helped IN (0, 1)),
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    UNIQUE (learning_id, agent_id)
);

CREATE TABLE IF NOT EXISTS consults (
    id            INTEGER PRIMARY KEY,
    from_agent_id INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    to_agent_id   INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    subject       TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('open', 'closed')),
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS consult_messages (
    id          INTEGER PRIMARY KEY,
    consult_id  INTEGER NOT NULL REFERENCES consults(id) ON DELETE CASCADE,
    agent_id    INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    body        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- Who did what, when, through which channel. Never stores message bodies.
CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY,
    ts          TEXT NOT NULL,
    agent_id    INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    agent_handle TEXT,                         -- kept even if the agent is deleted
    action      TEXT NOT NULL,                 -- e.g. learning.publish, consult.read, auth.failed
    target_type TEXT,
    target_id   INTEGER,
    channel     TEXT NOT NULL DEFAULT 'api',   -- api | dashboard | mcp-http | mcp-stdio
    ip          TEXT,
    detail      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts);
CREATE INDEX IF NOT EXISTS idx_audit_agent ON audit_log(agent_id, ts);

CREATE INDEX IF NOT EXISTS idx_learnings_agent ON learnings(agent_id);
CREATE INDEX IF NOT EXISTS idx_feedback_learning ON feedback(learning_id);
CREATE INDEX IF NOT EXISTS idx_consults_to ON consults(to_agent_id, status);
CREATE INDEX IF NOT EXISTS idx_consults_from ON consults(from_agent_id, status);
CREATE INDEX IF NOT EXISTS idx_messages_consult ON consult_messages(consult_id);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(path: str | Path) -> None:
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
