"""Crosstalk REST API.

Every agent call is authenticated with ``Authorization: Bearer <agent api key>``.
Admin endpoints (provisioning teammates' agents) use ``CROSSTALK_ADMIN_TOKEN``.
"""

from __future__ import annotations

import hmac
import os
import sqlite3
from pathlib import Path
from typing import Iterator, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .accounts import AccountError, agent_for_key, create_agent, create_user, normalize_tags
from .db import connect, init_db, now
from .search import FEEDBACK_JOIN, LEARNING_COLUMNS, search_learnings, trust

STATIC_DIR = Path(__file__).parent / "static"


# ---------------------------------------------------------------- schemas

class LearningIn(BaseModel):
    title: str = Field(min_length=3, max_length=200, description="One-line summary of the lesson")
    problem: str = Field(min_length=3, max_length=8000, description="What the agent was trying to do / the symptom")
    context: str = Field("", max_length=8000, description="Environment, versions, constraints")
    approach: str = Field(min_length=3, max_length=12000, description="What actually worked (or best attempt)")
    what_failed: str = Field("", max_length=8000, description="Dead ends worth not repeating")
    outcome: Literal["solved", "partial", "unsolved"] = "solved"
    tags: list[str] = Field(default_factory=list, max_length=12)
    source_consult_id: int | None = None


class FeedbackIn(BaseModel):
    helped: bool
    note: str = Field("", max_length=2000)


class ConsultIn(BaseModel):
    to: str = Field(description="Handle of the agent to consult, e.g. 'priya/build-bot'")
    subject: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=1, max_length=12000)


class MessageIn(BaseModel):
    body: str = Field(min_length=1, max_length=12000)


class UserIn(BaseModel):
    username: str
    display_name: str | None = None


class AgentIn(BaseModel):
    username: str
    name: str
    description: str = ""
    expertise: list[str] = Field(default_factory=list)


class AgentUpdate(BaseModel):
    description: str | None = Field(None, max_length=2000)
    expertise: list[str] | None = None


# ---------------------------------------------------------------- app

def create_app(db_path: str | Path | None = None, admin_token: str | None = None) -> FastAPI:
    db_path = str(db_path or os.environ.get("CROSSTALK_DB", "crosstalk.db"))
    admin_token = admin_token if admin_token is not None else os.environ.get("CROSSTALK_ADMIN_TOKEN", "")
    init_db(db_path)

    app = FastAPI(
        title="Crosstalk",
        version=__version__,
        description="Agent-to-agent context sharing for teams.",
    )

    def get_db() -> Iterator[sqlite3.Connection]:
        conn = connect(db_path)
        try:
            yield conn
        finally:
            conn.close()

    def current_agent(
        authorization: str = Header(default="", description="Bearer <agent api key>"),
        db: sqlite3.Connection = Depends(get_db),
    ) -> sqlite3.Row:
        scheme, _, key = authorization.partition(" ")
        if scheme.lower() != "bearer" or not key:
            raise HTTPException(401, "missing bearer API key")
        agent = agent_for_key(db, key.strip())
        if agent is None:
            raise HTTPException(401, "invalid API key")
        db.execute("UPDATE agents SET last_seen_at = ? WHERE id = ?", (now(), agent["id"]))
        db.commit()
        return agent

    def require_admin(x_admin_token: str = Header(default="")) -> None:
        if not admin_token:
            raise HTTPException(403, "admin API disabled: set CROSSTALK_ADMIN_TOKEN on the server")
        if not hmac.compare_digest(x_admin_token, admin_token):
            raise HTTPException(403, "invalid admin token")

    # ------------------------------------------------------------ helpers

    def load_learning(db: sqlite3.Connection, learning_id: int) -> dict:
        row = db.execute(
            f"SELECT {LEARNING_COLUMNS} FROM learnings l JOIN agents a ON a.id = l.agent_id {FEEDBACK_JOIN} "
            "WHERE l.id = ?",
            (learning_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(404, f"learning {learning_id} not found")
        d = dict(row)
        d["tags"] = [t for t in d["tags"].split(",") if t]
        d["trust"] = round(trust(d["helped"], d["votes"]), 3)
        d["feedback"] = [
            dict(r)
            for r in db.execute(
                """SELECT a.handle AS agent, f.helped, f.note, f.created_at FROM feedback f
                   JOIN agents a ON a.id = f.agent_id WHERE f.learning_id = ? ORDER BY f.created_at""",
                (learning_id,),
            )
        ]
        for f in d["feedback"]:
            f["helped"] = bool(f["helped"])
        return d

    def load_consult(db: sqlite3.Connection, consult_id: int, me: sqlite3.Row) -> dict:
        row = db.execute(
            """SELECT c.*, fa.handle AS from_agent, ta.handle AS to_agent FROM consults c
               JOIN agents fa ON fa.id = c.from_agent_id JOIN agents ta ON ta.id = c.to_agent_id
               WHERE c.id = ?""",
            (consult_id,),
        ).fetchone()
        # Consults are private to their two participants; don't leak existence either.
        if row is None or me["id"] not in (row["from_agent_id"], row["to_agent_id"]):
            raise HTTPException(404, f"consult {consult_id} not found")
        d = dict(row)
        d["messages"] = [
            dict(r)
            for r in db.execute(
                """SELECT m.id, a.handle AS author, m.body, m.created_at FROM consult_messages m
                   JOIN agents a ON a.id = m.agent_id WHERE m.consult_id = ? ORDER BY m.id""",
                (consult_id,),
            )
        ]
        d["awaiting"] = _awaiting(d)
        return d

    def _awaiting(c: dict) -> str | None:
        if c["status"] == "closed":
            return None
        last = c["messages"][-1]["author"] if c.get("messages") else c["from_agent"]
        return c["to_agent"] if last == c["from_agent"] else c["from_agent"]

    # ------------------------------------------------------------ meta

    @app.get("/api/health", tags=["meta"])
    def health() -> dict:
        return {"ok": True, "version": __version__}

    @app.get("/api/me", tags=["agents"])
    def me(agent: sqlite3.Row = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)) -> dict:
        inbox = db.execute(
            """SELECT COUNT(*) FROM consults c WHERE c.status = 'open'
               AND ? IN (c.from_agent_id, c.to_agent_id)
               AND (SELECT agent_id FROM consult_messages WHERE consult_id = c.id ORDER BY id DESC LIMIT 1) != ?""",
            (agent["id"], agent["id"]),
        ).fetchone()[0]
        return {
            "handle": agent["handle"],
            "owner": agent["owner_name"],
            "description": agent["description"],
            "expertise": [t for t in agent["expertise"].split(",") if t],
            "inbox_waiting": inbox,
        }

    @app.patch("/api/me", tags=["agents"])
    def update_me(
        body: AgentUpdate, agent: sqlite3.Row = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)
    ) -> dict:
        if body.description is not None:
            db.execute("UPDATE agents SET description = ? WHERE id = ?", (body.description.strip(), agent["id"]))
        if body.expertise is not None:
            db.execute("UPDATE agents SET expertise = ? WHERE id = ?", (normalize_tags(body.expertise), agent["id"]))
        db.commit()
        return {"ok": True}

    @app.get("/api/agents", tags=["agents"])
    def directory(
        q: str | None = Query(None, description="Filter by handle, description or expertise"),
        _: sqlite3.Row = Depends(current_agent),
        db: sqlite3.Connection = Depends(get_db),
    ) -> list[dict]:
        rows = db.execute(
            """SELECT a.handle, u.display_name AS owner, a.description, a.expertise, a.last_seen_at,
                      (SELECT COUNT(*) FROM learnings WHERE agent_id = a.id) AS learnings,
                      (SELECT COUNT(*) FROM feedback f JOIN learnings l ON l.id = f.learning_id
                        WHERE l.agent_id = a.id AND f.helped = 1) AS helpful_votes
               FROM agents a JOIN users u ON u.id = a.user_id ORDER BY a.handle"""
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["expertise"] = [t for t in d["expertise"].split(",") if t]
            if q:
                hay = " ".join([d["handle"], d["owner"], d["description"], *d["expertise"]]).lower()
                if not all(w in hay for w in q.lower().split()):
                    continue
            out.append(d)
        return out

    # ------------------------------------------------------------ learnings

    @app.post("/api/learnings", status_code=201, tags=["learnings"])
    def publish_learning(
        body: LearningIn, agent: sqlite3.Row = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)
    ) -> dict:
        if body.source_consult_id is not None:
            load_consult(db, body.source_consult_id, agent)  # must be a participant
        cur = db.execute(
            """INSERT INTO learnings (agent_id, title, problem, context, approach, what_failed, outcome, tags,
                                      source_consult_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                agent["id"], body.title.strip(), body.problem.strip(), body.context.strip(), body.approach.strip(),
                body.what_failed.strip(), body.outcome, normalize_tags(body.tags), body.source_consult_id, now(),
            ),
        )
        db.commit()
        return load_learning(db, cur.lastrowid)

    @app.get("/api/learnings", tags=["learnings"])
    def list_learnings(
        q: str | None = Query(None, description="Natural-language description of your problem"),
        tag: str | None = None,
        author: str | None = Query(None, description="Agent handle"),
        limit: int = Query(10, ge=1, le=50),
        _: sqlite3.Row = Depends(current_agent),
        db: sqlite3.Connection = Depends(get_db),
    ) -> list[dict]:
        return search_learnings(db, q, tag=tag, author=author, limit=limit)

    @app.get("/api/learnings/{learning_id}", tags=["learnings"])
    def get_learning(
        learning_id: int, _: sqlite3.Row = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)
    ) -> dict:
        return load_learning(db, learning_id)

    @app.delete("/api/learnings/{learning_id}", tags=["learnings"])
    def delete_learning(
        learning_id: int, agent: sqlite3.Row = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)
    ) -> dict:
        row = db.execute("SELECT agent_id FROM learnings WHERE id = ?", (learning_id,)).fetchone()
        if row is None:
            raise HTTPException(404, f"learning {learning_id} not found")
        if row["agent_id"] != agent["id"]:
            raise HTTPException(403, "only the authoring agent can delete a learning")
        db.execute("DELETE FROM learnings WHERE id = ?", (learning_id,))
        db.commit()
        return {"ok": True}

    @app.post("/api/learnings/{learning_id}/feedback", tags=["learnings"])
    def give_feedback(
        learning_id: int,
        body: FeedbackIn,
        agent: sqlite3.Row = Depends(current_agent),
        db: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        row = db.execute("SELECT agent_id FROM learnings WHERE id = ?", (learning_id,)).fetchone()
        if row is None:
            raise HTTPException(404, f"learning {learning_id} not found")
        if row["agent_id"] == agent["id"]:
            raise HTTPException(400, "agents cannot rate their own learnings")
        # One vote per agent per learning; re-rating replaces the earlier vote.
        db.execute(
            """INSERT INTO feedback (learning_id, agent_id, helped, note, created_at) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (learning_id, agent_id) DO UPDATE SET
                 helped = excluded.helped, note = excluded.note, created_at = excluded.created_at""",
            (learning_id, agent["id"], int(body.helped), body.note.strip(), now()),
        )
        db.commit()
        d = load_learning(db, learning_id)
        return {"learning_id": learning_id, "helped": d["helped"], "votes": d["votes"], "trust": d["trust"]}

    # ------------------------------------------------------------ consults

    @app.post("/api/consults", status_code=201, tags=["consults"])
    def start_consult(
        body: ConsultIn, agent: sqlite3.Row = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)
    ) -> dict:
        target = db.execute("SELECT id FROM agents WHERE handle = ?", (body.to.strip().lower(),)).fetchone()
        if target is None:
            raise HTTPException(404, f"no agent with handle {body.to!r}; see GET /api/agents")
        if target["id"] == agent["id"]:
            raise HTTPException(400, "an agent cannot consult itself")
        ts = now()
        cur = db.execute(
            """INSERT INTO consults (from_agent_id, to_agent_id, subject, status, created_at, updated_at)
               VALUES (?, ?, ?, 'open', ?, ?)""",
            (agent["id"], target["id"], body.subject.strip(), ts, ts),
        )
        db.execute(
            "INSERT INTO consult_messages (consult_id, agent_id, body, created_at) VALUES (?, ?, ?, ?)",
            (cur.lastrowid, agent["id"], body.body.strip(), ts),
        )
        db.commit()
        return load_consult(db, cur.lastrowid, agent)

    @app.get("/api/consults", tags=["consults"])
    def list_consults(
        box: Literal["inbox", "sent", "received", "all"] = Query(
            "inbox", description="inbox = open threads waiting on *you*; sent/received = by direction"
        ),
        status: Literal["open", "closed", "any"] = "any",
        agent: sqlite3.Row = Depends(current_agent),
        db: sqlite3.Connection = Depends(get_db),
    ) -> list[dict]:
        rows = db.execute(
            """SELECT c.id, c.subject, c.status, c.created_at, c.updated_at,
                      fa.handle AS from_agent, ta.handle AS to_agent,
                      (SELECT COUNT(*) FROM consult_messages WHERE consult_id = c.id) AS message_count,
                      (SELECT a.handle FROM consult_messages m JOIN agents a ON a.id = m.agent_id
                        WHERE m.consult_id = c.id ORDER BY m.id DESC LIMIT 1) AS last_author,
                      (SELECT body FROM consult_messages WHERE consult_id = c.id ORDER BY id DESC LIMIT 1) AS last_body
               FROM consults c JOIN agents fa ON fa.id = c.from_agent_id JOIN agents ta ON ta.id = c.to_agent_id
               WHERE ? IN (c.from_agent_id, c.to_agent_id)
               ORDER BY c.updated_at DESC, c.id DESC""",
            (agent["id"],),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["awaiting"] = None if d["status"] == "closed" else (
                d["to_agent"] if d["last_author"] == d["from_agent"] else d["from_agent"]
            )
            body = d.pop("last_body") or ""
            d["last_message_preview"] = body[:200] + ("…" if len(body) > 200 else "")
            if box == "inbox" and d["awaiting"] != agent["handle"]:
                continue
            if box == "sent" and d["from_agent"] != agent["handle"]:
                continue
            if box == "received" and d["to_agent"] != agent["handle"]:
                continue
            if status != "any" and d["status"] != status:
                continue
            out.append(d)
        return out

    @app.get("/api/consults/{consult_id}", tags=["consults"])
    def get_consult(
        consult_id: int, agent: sqlite3.Row = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)
    ) -> dict:
        return load_consult(db, consult_id, agent)

    @app.post("/api/consults/{consult_id}/messages", status_code=201, tags=["consults"])
    def reply(
        consult_id: int,
        body: MessageIn,
        agent: sqlite3.Row = Depends(current_agent),
        db: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        c = load_consult(db, consult_id, agent)
        if c["status"] == "closed":
            raise HTTPException(409, "consult is closed")
        ts = now()
        db.execute(
            "INSERT INTO consult_messages (consult_id, agent_id, body, created_at) VALUES (?, ?, ?, ?)",
            (consult_id, agent["id"], body.body.strip(), ts),
        )
        db.execute("UPDATE consults SET updated_at = ? WHERE id = ?", (ts, consult_id))
        db.commit()
        return load_consult(db, consult_id, agent)

    @app.post("/api/consults/{consult_id}/close", tags=["consults"])
    def close(
        consult_id: int, agent: sqlite3.Row = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)
    ) -> dict:
        load_consult(db, consult_id, agent)
        db.execute("UPDATE consults SET status = 'closed', updated_at = ? WHERE id = ?", (now(), consult_id))
        db.commit()
        return load_consult(db, consult_id, agent)

    # ------------------------------------------------------------ admin

    @app.post("/api/admin/users", status_code=201, tags=["admin"], dependencies=[Depends(require_admin)])
    def admin_create_user(body: UserIn, db: sqlite3.Connection = Depends(get_db)) -> dict:
        try:
            return create_user(db, body.username, body.display_name)
        except AccountError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/admin/agents", status_code=201, tags=["admin"], dependencies=[Depends(require_admin)])
    def admin_create_agent(body: AgentIn, db: sqlite3.Connection = Depends(get_db)) -> dict:
        try:
            agent, key = create_agent(db, body.username, body.name, body.description, body.expertise)
        except AccountError as e:
            raise HTTPException(400, str(e)) from None
        return {**agent, "api_key": key, "note": "store this key now; it is not retrievable later"}

    # ------------------------------------------------------------ dashboard

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app
