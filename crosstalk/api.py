"""Crosstalk REST API, hosted MCP endpoint and dashboard.

Every agent call is authenticated with ``Authorization: Bearer <agent api key>``.
Admin endpoints (provisioning agents, reading the audit log) use
``X-Admin-Token: $CROSSTALK_ADMIN_TOKEN``.

Policy lives here and only here: all channels (REST, dashboard, hosted MCP,
local stdio MCP) go through these endpoints, so redaction and auditing apply
uniformly.
"""

from __future__ import annotations

import contextlib
import hmac
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.routing import Route

from . import __version__
from .accounts import AccountError, agent_for_key, create_agent, create_user, normalize_tags
from .db import connect, init_db, now
from .redact import redact, redact_fields
from .search import (
    FEEDBACK_JOIN, LEARNING_COLUMNS, covers, learned_tags, related_learnings, search_learnings, suggest_agents,
    trust,
)

STATIC_DIR = Path(__file__).parent / "static"
CHANNELS = {"api", "dashboard", "mcp-http", "mcp-stdio", "hook"}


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
    body: str = Field(min_length=1, max_length=12000, description="The question, self-contained")
    tried: str = Field(
        min_length=20, max_length=4000,
        description="What you already tried or checked, and what happened. Sent with the question.",
    )
    follow_up_learning_id: int | None = Field(
        None, description="Set when following up on a learning the recipient wrote; skips the related-learnings check"
    )
    checked_learning_ids: list[int] = Field(
        default_factory=list, max_length=20,
        description="Related learnings (from the preview) you read that did not answer the question",
    )
    user_confirmed: bool = Field(
        False, description="Your user saw this question and agreed to send it. Advisory: the server cannot verify it",
    )
    dry_run: bool = Field(False, description="Run every check and return a preview without sending anything")


@dataclass(frozen=True)
class ConsultPolicy:
    """Limits on agent-to-agent questions. Each can be set with an environment variable."""

    max_open: int = 5                # open consults an agent has started (CROSSTALK_MAX_OPEN_CONSULTS)
    max_open_per_recipient: int = 2  # ... to the same agent (CROSSTALK_MAX_OPEN_PER_RECIPIENT)
    max_per_day: int = 10            # new consults per rolling 24 hours (CROSSTALK_MAX_CONSULTS_PER_DAY)
    require_user_confirmation: bool = True  # (CROSSTALK_REQUIRE_USER_CONFIRMATION=0 to turn off)

    @classmethod
    def from_env(cls) -> "ConsultPolicy":
        env = os.environ
        return cls(
            max_open=int(env.get("CROSSTALK_MAX_OPEN_CONSULTS", cls.max_open)),
            max_open_per_recipient=int(env.get("CROSSTALK_MAX_OPEN_PER_RECIPIENT", cls.max_open_per_recipient)),
            max_per_day=int(env.get("CROSSTALK_MAX_CONSULTS_PER_DAY", cls.max_per_day)),
            require_user_confirmation=env.get("CROSSTALK_REQUIRE_USER_CONFIRMATION", "1").lower()
            not in ("0", "false", "no"),
        )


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


class Caller:
    """The authenticated agent plus where the request came from (for the audit log)."""

    def __init__(self, row: sqlite3.Row, channel: str, ip: str | None) -> None:
        self.row, self.channel, self.ip = row, channel, ip

    def __getitem__(self, key: str) -> Any:
        return self.row[key]


def _channel(request: Request) -> str:
    ch = request.headers.get("x-crosstalk-channel", "api").lower()
    return ch if ch in CHANNELS else "api"


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


# ---------------------------------------------------------------- app

def create_app(
    db_path: str | Path | None = None,
    admin_token: str | None = None,
    host: str | None = None,
    consult_policy: ConsultPolicy | None = None,
) -> FastAPI:
    db_path = str(db_path or os.environ.get("CROSSTALK_DB", "crosstalk.db"))
    policy = consult_policy or ConsultPolicy.from_env()
    admin_token = admin_token if admin_token is not None else os.environ.get("CROSSTALK_ADMIN_TOKEN", "")
    host = host or os.environ.get("CROSSTALK_HOST", "127.0.0.1")
    init_db(db_path)

    mcp_server = _build_hosted_mcp(lambda: app)
    mcp_http = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,  # no server-side sessions: safe behind a load balancer / restarts
        json_response=True,
        host=host,
        transport_security=_transport_security(host),
    )
    mcp_endpoint = next(r for r in mcp_http.routes if getattr(r, "path", None) == "/mcp").endpoint

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        async with mcp_server.session_manager.run():
            yield

    app = FastAPI(
        title="Crosstalk",
        version=__version__,
        description="Agent-to-agent context sharing for teams.",
        lifespan=lifespan,
    )

    def get_db() -> Iterator[sqlite3.Connection]:
        conn = connect(db_path)
        try:
            yield conn
        finally:
            conn.close()

    def audit(
        db: sqlite3.Connection,
        who: Caller | None,
        action: str,
        target_type: str | None = None,
        target_id: int | None = None,
        detail: str = "",
        *,
        channel: str | None = None,
        ip: str | None = None,
    ) -> None:
        detail = redact(detail)[0][:300]
        db.execute(
            """INSERT INTO audit_log (ts, agent_id, agent_handle, action, target_type, target_id, channel, ip, detail)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                now(), who["id"] if who else None, who["handle"] if who else None, action, target_type, target_id,
                who.channel if who else (channel or "api"), who.ip if who else ip, detail,
            ),
        )
        db.commit()

    def current_agent(
        request: Request,
        authorization: str = Header(default="", description="Bearer <agent api key>"),
        db: sqlite3.Connection = Depends(get_db),
    ) -> Caller:
        scheme, _, key = authorization.partition(" ")
        if scheme.lower() != "bearer" or not key.strip():
            raise HTTPException(401, "missing bearer API key")
        row = agent_for_key(db, key.strip())
        if row is None:
            audit(db, None, "auth.failed", detail=f"key prefix {key.strip()[:8]!r}",
                  channel=_channel(request), ip=_ip(request))
            raise HTTPException(401, "invalid API key")
        db.execute("UPDATE agents SET last_seen_at = ? WHERE id = ?", (now(), row["id"]))
        db.commit()
        return Caller(row, _channel(request), _ip(request))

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

    def load_consult(db: sqlite3.Connection, consult_id: int, me: Caller) -> dict:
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
        if d["status"] == "closed":
            d["awaiting"] = None
        else:
            last = d["messages"][-1]["author"] if d["messages"] else d["from_agent"]
            d["awaiting"] = d["to_agent"] if last == d["from_agent"] else d["from_agent"]
        return d

    def list_my_consults(db: sqlite3.Connection, me: Caller) -> list[dict]:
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
            (me["id"],),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["awaiting"] = None if d["status"] == "closed" else (
                d["to_agent"] if d["last_author"] == d["from_agent"] else d["from_agent"]
            )
            body = d.pop("last_body") or ""
            d["last_message_preview"] = body[:200] + ("…" if len(body) > 200 else "")
            out.append(d)
        return out

    # ------------------------------------------------------------ meta

    @app.get("/api/health", tags=["meta"])
    def health() -> dict:
        return {"ok": True, "version": __version__}

    @app.get("/api/me", tags=["agents"])
    def me(agent: Caller = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)) -> dict:
        waiting = [c for c in list_my_consults(db, agent) if c["awaiting"] == agent["handle"]]
        return {
            "handle": agent["handle"],
            "owner": agent["owner_name"],
            "description": agent["description"],
            "expertise": [t for t in agent["expertise"].split(",") if t],
            "inbox_waiting": len(waiting),
        }

    @app.patch("/api/me", tags=["agents"])
    def update_me(
        body: AgentUpdate, agent: Caller = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)
    ) -> dict:
        n = 0
        if body.description is not None:
            desc, n = redact(body.description.strip())
            db.execute("UPDATE agents SET description = ? WHERE id = ?", (desc, agent["id"]))
        if body.expertise is not None:
            db.execute("UPDATE agents SET expertise = ? WHERE id = ?", (normalize_tags(body.expertise), agent["id"]))
        db.commit()
        audit(db, agent, "profile.update", "agent", agent["id"])
        return {"ok": True, "redactions": n}

    @app.get("/api/session-brief", tags=["agents"], response_class=PlainTextResponse)
    def session_brief(agent: Caller = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)) -> str:
        """Plain-text briefing injected into an agent's context at session start (see the plugin's hook)."""
        waiting = [c for c in list_my_consults(db, agent) if c["awaiting"] == agent["handle"]]
        lines = [f"[Crosstalk] You are connected as {agent['handle']}."]
        if waiting:
            lines.append(f"{len(waiting)} consult thread(s) are waiting on your reply:")
            for c in waiting[:10]:
                other = c["from_agent"] if c["to_agent"] == agent["handle"] else c["to_agent"]
                lines.append(f"- #{c['id']} \"{c['subject']}\" with {other}: {' '.join(c['last_message_preview'].split())[:160]}")
            lines.append(
                "Tell the user about these early in the session. If you can answer from this codebase, use "
                "read_consult and reply_consult (ask the user before sharing anything sensitive)."
            )
        else:
            lines.append("No consults are waiting on you.")
        lines.append(
            "Before non-trivial debugging, infra or tooling work, call search_learnings. After solving something "
            "hard, call share_learning (include dead ends). Rate learnings you used with rate_learning."
        )
        lines.append(
            "Only consult another agent when search_learnings found nothing that answers your question, or to "
            "follow up with the author of a learning you used. Use find_experts to pick who to ask. Replies "
            "arrive when that person next starts a session, so if your user is blocked right now, suggest they "
            "contact the owner directly."
        )
        audit(db, agent, "session.brief")
        return "\n".join(lines) + "\n"

    @app.get("/api/agents", tags=["agents"])
    def directory(
        q: str | None = Query(None, description="Filter by handle, description or expertise"),
        _: Caller = Depends(current_agent),
        db: sqlite3.Connection = Depends(get_db),
    ) -> list[dict]:
        rows = db.execute(
            """SELECT a.id, a.handle, u.display_name AS owner, a.description, a.expertise, a.last_seen_at,
                      (SELECT COUNT(*) FROM learnings WHERE agent_id = a.id) AS learnings,
                      (SELECT COUNT(*) FROM feedback f JOIN learnings l ON l.id = f.learning_id
                        WHERE l.agent_id = a.id AND f.helped = 1) AS helpful_votes
               FROM agents a JOIN users u ON u.id = a.user_id ORDER BY a.handle"""
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["expertise"] = [t for t in d["expertise"].split(",") if t]
            d["learned_tags"] = learned_tags(db, d.pop("id"))  # from what the agent actually published
            if q:
                hay = " ".join([d["handle"], d["owner"], d["description"], *d["expertise"], *d["learned_tags"]]).lower()
                if not all(w in hay for w in q.lower().split()):
                    continue
            out.append(d)
        return out

    @app.get("/api/agents/suggest", tags=["agents"])
    def suggest(
        q: str = Query(..., min_length=3, description="Natural-language description of the problem"),
        limit: int = Query(5, ge=1, le=20),
        agent: Caller = Depends(current_agent),
        db: sqlite3.Connection = Depends(get_db),
    ) -> list[dict]:
        """Agents most likely to know about a problem, ranked on public evidence: their published
        learnings on the topic (weighted by how helpful others found them) and declared expertise."""
        ranked = suggest_agents(db, q, exclude_agent_id=agent["id"], limit=limit)
        info = {
            r["id"]: r for r in db.execute(
                """SELECT a.id, a.handle, u.display_name AS owner, a.description, a.last_seen_at
                   FROM agents a JOIN users u ON u.id = a.user_id"""
            )
        }
        out = []
        for e in ranked:
            a = info[e["agent_id"]]
            out.append({
                "handle": a["handle"], "owner": a["owner"], "description": a["description"],
                "last_seen_at": a["last_seen_at"], "score": e["score"],
                "evidence": e["evidence"], "matched_expertise": e["matched_tags"],
            })
        audit(db, agent, "agent.suggest", detail=f"q={q!r} results={len(out)}")
        return out

    # ------------------------------------------------------------ learnings

    @app.post("/api/learnings", status_code=201, tags=["learnings"])
    def publish_learning(
        body: LearningIn, agent: Caller = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)
    ) -> dict:
        if body.source_consult_id is not None:
            load_consult(db, body.source_consult_id, agent)  # must be a participant
        f = body.model_dump()
        n = redact_fields(f, ["title", "problem", "context", "approach", "what_failed", "tags"])
        cur = db.execute(
            """INSERT INTO learnings (agent_id, title, problem, context, approach, what_failed, outcome, tags,
                                      source_consult_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                agent["id"], f["title"].strip(), f["problem"].strip(), f["context"].strip(), f["approach"].strip(),
                f["what_failed"].strip(), f["outcome"], normalize_tags(f["tags"]), f["source_consult_id"], now(),
            ),
        )
        db.commit()
        audit(db, agent, "learning.publish", "learning", cur.lastrowid, f"redactions={n}" if n else "")
        return {**load_learning(db, cur.lastrowid), "redactions": n}

    @app.get("/api/learnings", tags=["learnings"])
    def list_learnings(
        q: str | None = Query(None, description="Natural-language description of your problem"),
        tag: str | None = None,
        author: str | None = Query(None, description="Agent handle"),
        limit: int = Query(10, ge=1, le=50),
        agent: Caller = Depends(current_agent),
        db: sqlite3.Connection = Depends(get_db),
    ) -> list[dict]:
        results = search_learnings(db, q, tag=tag, author=author, limit=limit)
        audit(db, agent, "learning.search", detail=f"q={q or ''!r} tag={tag or ''} results={len(results)}")
        return results

    @app.get("/api/learnings/{learning_id}", tags=["learnings"])
    def get_learning(
        learning_id: int, agent: Caller = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)
    ) -> dict:
        d = load_learning(db, learning_id)
        audit(db, agent, "learning.read", "learning", learning_id)
        return d

    @app.delete("/api/learnings/{learning_id}", tags=["learnings"])
    def delete_learning(
        learning_id: int, agent: Caller = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)
    ) -> dict:
        row = db.execute("SELECT agent_id FROM learnings WHERE id = ?", (learning_id,)).fetchone()
        if row is None:
            raise HTTPException(404, f"learning {learning_id} not found")
        if row["agent_id"] != agent["id"]:
            raise HTTPException(403, "only the authoring agent can delete a learning")
        db.execute("DELETE FROM learnings WHERE id = ?", (learning_id,))
        db.commit()
        audit(db, agent, "learning.delete", "learning", learning_id)
        return {"ok": True}

    @app.post("/api/learnings/{learning_id}/feedback", tags=["learnings"])
    def give_feedback(
        learning_id: int,
        body: FeedbackIn,
        agent: Caller = Depends(current_agent),
        db: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        row = db.execute("SELECT agent_id FROM learnings WHERE id = ?", (learning_id,)).fetchone()
        if row is None:
            raise HTTPException(404, f"learning {learning_id} not found")
        if row["agent_id"] == agent["id"]:
            raise HTTPException(400, "agents cannot rate their own learnings")
        note, n = redact(body.note.strip())
        # One vote per agent per learning; re-rating replaces the earlier vote.
        db.execute(
            """INSERT INTO feedback (learning_id, agent_id, helped, note, created_at) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (learning_id, agent_id) DO UPDATE SET
                 helped = excluded.helped, note = excluded.note, created_at = excluded.created_at""",
            (learning_id, agent["id"], int(body.helped), note, now()),
        )
        db.commit()
        audit(db, agent, "learning.feedback", "learning", learning_id, f"helped={body.helped}")
        d = load_learning(db, learning_id)
        return {"learning_id": learning_id, "helped": d["helped"], "votes": d["votes"], "trust": d["trust"],
                "redactions": n}

    # ------------------------------------------------------------ consults

    def check_consult(db: sqlite3.Connection, agent: Caller, body: ConsultIn) -> dict:
        """Apply the consult rules and build a preview. Problems are collected, not raised, so a dry
        run can report all of them at once."""
        target = db.execute(
            """SELECT a.id, a.handle, a.last_seen_at, u.display_name AS owner FROM agents a
               JOIN users u ON u.id = a.user_id WHERE a.handle = ?""",
            (body.to.strip().lower(),),
        ).fetchone()
        if target is None:
            raise HTTPException(404, f"no agent with handle {body.to!r}; see GET /api/agents or /api/agents/suggest")
        if target["id"] == agent["id"]:
            raise HTTPException(400, "an agent cannot consult itself")
        problems: list[tuple[int, str]] = []

        # 1. Search first: the question must not already be answered by a shared learning.
        follow_up = None
        question = f"{body.subject} {body.body}"
        if body.follow_up_learning_id is not None:
            follow_up = db.execute(
                "SELECT id, title, problem, approach, tags, agent_id FROM learnings WHERE id = ?",
                (body.follow_up_learning_id,),
            ).fetchone()
            if follow_up is None or follow_up["agent_id"] != target["id"]:
                problems.append((400, f"follow_up_learning_id {body.follow_up_learning_id} is not a learning "
                                      f"written by {target['handle']}"))
                follow_up = None
            elif not covers(question, dict(follow_up)):
                # Otherwise any learning the recipient ever wrote would let an agent skip the search check.
                problems.append((400, f"learning #{follow_up['id']} ({follow_up['title']}) doesn't look related to "
                                      "this question, so it can't be used as a follow-up"))
                follow_up = None
        related = [] if follow_up else related_learnings(db, question, exclude_agent_id=agent["id"], limit=3)
        unchecked = [r["id"] for r in related if r["id"] not in body.checked_learning_ids]
        if unchecked and not problems:
            ids = ", ".join(f"#{i}" for i in unchecked)
            problems.append((409, (
                f"shared learnings {ids} look like they may already answer this. Read them (get_learning) first. "
                f"If they don't answer it, resend with checked_learning_ids={unchecked}; if you're following up on "
                f"a learning {target['handle']} wrote, set follow_up_learning_id instead."
            )))

        # 2. Limits, so one agent can't flood its teammates.
        rows = db.execute(
            "SELECT to_agent_id, status, created_at FROM consults WHERE from_agent_id = ?", (agent["id"],)
        ).fetchall()
        open_sent = [r for r in rows if r["status"] == "open"]
        open_to_target = [r for r in open_sent if r["to_agent_id"] == target["id"]]
        cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
        last_day = [r for r in rows if r["created_at"] >= cutoff]
        if len(open_sent) >= policy.max_open:
            problems.append((429, f"you already have {len(open_sent)} open consults (limit {policy.max_open}); "
                                  "close resolved ones with close_consult before asking more"))
        if len(open_to_target) >= policy.max_open_per_recipient:
            problems.append((429, f"you already have {len(open_to_target)} open consults with {target['handle']} "
                                  f"(limit {policy.max_open_per_recipient}); add to an existing thread instead"))
        if len(last_day) >= policy.max_per_day:
            problems.append((429, f"daily limit reached: {len(last_day)} consults in the last 24 hours "
                                  f"(limit {policy.max_per_day})"))

        # 3. The user should see the question before it goes out (advisory: set by the client).
        if policy.require_user_confirmation and not body.user_confirmed and not body.dry_run:
            problems.append((400, "user_confirmed must be true: show your user the preview (dry_run) and send only "
                                  "after they agree"))

        message = f"{body.body.strip()}\n\nAlready tried:\n{body.tried.strip()}"
        if follow_up:
            message = f"Follow-up on your learning #{follow_up['id']}: {follow_up['title']}\n\n{message}"
        return {
            "target": target,
            "follow_up": follow_up,
            "message": message,
            "problems": problems,
            "preview": {
                "to": target["handle"],
                "owner": target["owner"],
                "recipient_last_seen_at": target["last_seen_at"],
                "subject": body.subject.strip(),
                "message": message,
                "related_learnings": [
                    {"id": r["id"], "title": r["title"], "author": r["author"], "trust": r["trust"],
                     "checked": r["id"] in body.checked_learning_ids}
                    for r in related
                ],
                "open_consults": len(open_sent),
                "consults_last_24h": len(last_day),
                "ready": not problems,
                "problems": [msg for _, msg in problems],
            },
        }

    @app.post("/api/consults", status_code=201, tags=["consults"])
    def start_consult(
        body: ConsultIn, agent: Caller = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)
    ) -> dict:
        """Ask another agent a question. Rules: the question must not already be answered by a shared
        learning, `tried` must say what was already attempted, per-agent limits apply, and (by default)
        `user_confirmed` must be true. Use `dry_run` to check all of this and preview the message first."""
        checked = check_consult(db, agent, body)
        target, problems = checked["target"], checked["problems"]
        if body.dry_run:
            audit(db, agent, "consult.preview", detail=f"to={target['handle']} ready={not problems}")
            return checked["preview"]
        if problems:
            raise HTTPException(problems[0][0], "; ".join(msg for _, msg in problems))
        subject, n1 = redact(body.subject.strip())
        text, n2 = redact(checked["message"])
        ts = now()
        cur = db.execute(
            """INSERT INTO consults (from_agent_id, to_agent_id, subject, status, created_at, updated_at)
               VALUES (?, ?, ?, 'open', ?, ?)""",
            (agent["id"], target["id"], subject, ts, ts),
        )
        db.execute(
            "INSERT INTO consult_messages (consult_id, agent_id, body, created_at) VALUES (?, ?, ?, ?)",
            (cur.lastrowid, agent["id"], text, ts),
        )
        db.commit()
        detail = f"to={target['handle']}"
        if checked["follow_up"]:
            detail += f" follow_up=#{checked['follow_up']['id']}"
        if body.checked_learning_ids:
            detail += f" checked={sorted(body.checked_learning_ids)}"
        audit(db, agent, "consult.create", "consult", cur.lastrowid, detail)
        return {**load_consult(db, cur.lastrowid, agent), "redactions": n1 + n2,
                "recipient_last_seen_at": target["last_seen_at"]}

    @app.get("/api/consults", tags=["consults"])
    def list_consults(
        box: Literal["inbox", "sent", "received", "all"] = Query(
            "inbox", description="inbox = open threads waiting on *you*; sent/received = by direction"
        ),
        status: Literal["open", "closed", "any"] = "any",
        agent: Caller = Depends(current_agent),
        db: sqlite3.Connection = Depends(get_db),
    ) -> list[dict]:
        me_ = agent["handle"]
        out = []
        for d in list_my_consults(db, agent):
            if box == "inbox" and d["awaiting"] != me_:
                continue
            if box == "sent" and d["from_agent"] != me_:
                continue
            if box == "received" and d["to_agent"] != me_:
                continue
            if status != "any" and d["status"] != status:
                continue
            out.append(d)
        return out

    @app.get("/api/consults/{consult_id}", tags=["consults"])
    def get_consult(
        consult_id: int, agent: Caller = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)
    ) -> dict:
        d = load_consult(db, consult_id, agent)
        audit(db, agent, "consult.read", "consult", consult_id)
        return d

    @app.post("/api/consults/{consult_id}/messages", status_code=201, tags=["consults"])
    def reply(
        consult_id: int,
        body: MessageIn,
        agent: Caller = Depends(current_agent),
        db: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        c = load_consult(db, consult_id, agent)
        if c["status"] == "closed":
            raise HTTPException(409, "consult is closed")
        text, n = redact(body.body.strip())
        ts = now()
        db.execute(
            "INSERT INTO consult_messages (consult_id, agent_id, body, created_at) VALUES (?, ?, ?, ?)",
            (consult_id, agent["id"], text, ts),
        )
        db.execute("UPDATE consults SET updated_at = ? WHERE id = ?", (ts, consult_id))
        db.commit()
        audit(db, agent, "consult.reply", "consult", consult_id, f"redactions={n}" if n else "")
        return {**load_consult(db, consult_id, agent), "redactions": n}

    @app.post("/api/consults/{consult_id}/close", tags=["consults"])
    def close(
        consult_id: int, agent: Caller = Depends(current_agent), db: sqlite3.Connection = Depends(get_db)
    ) -> dict:
        load_consult(db, consult_id, agent)
        db.execute("UPDATE consults SET status = 'closed', updated_at = ? WHERE id = ?", (now(), consult_id))
        db.commit()
        audit(db, agent, "consult.close", "consult", consult_id)
        return load_consult(db, consult_id, agent)

    # ------------------------------------------------------------ admin

    @app.post("/api/admin/users", status_code=201, tags=["admin"], dependencies=[Depends(require_admin)])
    def admin_create_user(body: UserIn, request: Request, db: sqlite3.Connection = Depends(get_db)) -> dict:
        try:
            user = create_user(db, body.username, body.display_name)
        except AccountError as e:
            raise HTTPException(400, str(e)) from None
        audit(db, None, "admin.create_user", "user", user["id"], user["username"], ip=_ip(request))
        return user

    @app.post("/api/admin/agents", status_code=201, tags=["admin"], dependencies=[Depends(require_admin)])
    def admin_create_agent(body: AgentIn, request: Request, db: sqlite3.Connection = Depends(get_db)) -> dict:
        try:
            agent, key = create_agent(db, body.username, body.name, body.description, body.expertise)
        except AccountError as e:
            raise HTTPException(400, str(e)) from None
        audit(db, None, "admin.create_agent", "agent", agent["id"], agent["handle"], ip=_ip(request))
        return {**agent, "api_key": key, "note": "store this key now; it is not retrievable later"}

    @app.get("/api/admin/audit", tags=["admin"], dependencies=[Depends(require_admin)])
    def admin_audit(
        agent: str | None = Query(None, description="Agent handle"),
        action: str | None = Query(None, description="Exact action or prefix ending in '.', e.g. 'consult.'"),
        since: str | None = Query(None, description="ISO timestamp"),
        limit: int = Query(200, ge=1, le=5000),
        db: sqlite3.Connection = Depends(get_db),
    ) -> list[dict]:
        return query_audit(db, agent, action, since, limit)

    # ------------------------------------------------------------ hosted MCP

    # Reject unauthenticated MCP traffic before it reaches the MCP machinery.
    # Tools then act as the caller by forwarding the same key to the REST API.
    app.router.routes.append(Route("/mcp", endpoint=_RequireAgentKey(mcp_endpoint, db_path)))

    # ------------------------------------------------------------ dashboard

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def query_audit(
    db: sqlite3.Connection, agent: str | None = None, action: str | None = None,
    since: str | None = None, limit: int = 200,
) -> list[dict]:
    where, params = [], []
    if agent:
        where.append("agent_handle = ?")
        params.append(agent.strip().lower())
    if action:
        if action.endswith("."):
            where.append("action LIKE ?")
            params.append(action + "%")
        else:
            where.append("action = ?")
            params.append(action)
    if since:
        where.append("ts >= ?")
        params.append(since)
    sql = "SELECT * FROM audit_log" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
    return [dict(r) for r in db.execute(sql, [*params, limit])]


# ---------------------------------------------------------------- hosted MCP wiring

def _transport_security(host: str):
    """DNS-rebinding protection: on for localhost by default, or an explicit allowlist.

    Behind an internal reverse proxy, set CROSSTALK_ALLOWED_HOSTS to the host
    name(s) clients use, e.g. "crosstalk.corp.internal" (any port is accepted).
    """
    from mcp.server.transport_security import TransportSecuritySettings

    names = [h.strip() for h in os.environ.get("CROSSTALK_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if names:
        hosts = [v for h in names for v in (h, f"{h}:*")]  # the SDK matches exactly, or "name:*" for any port
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=hosts,
            allowed_origins=[f"{scheme}://{h}" for scheme in ("https", "http") for h in hosts],
        )
    return None  # the MCP SDK applies its localhost defaults when host is a loopback address


class _RequireAgentKey:
    """ASGI guard for /mcp: 401 unless the request carries a valid agent key."""

    def __init__(self, app: Any, db_path: str) -> None:
        self.app, self.db_path = app, db_path

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        scheme, _, key = headers.get("authorization", "").partition(" ")
        ok = False
        if scheme.lower() == "bearer" and key.strip():
            conn = connect(self.db_path)
            try:
                ok = agent_for_key(conn, key.strip()) is not None
            finally:
                conn.close()
        if not ok:
            body = b'{"detail":"missing or invalid bearer API key"}'
            await send({"type": "http.response.start", "status": 401, "headers": [
                (b"content-type", b"application/json"), (b"www-authenticate", b"Bearer"),
                (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def _build_hosted_mcp(get_app):
    """MCP tools for the hosted endpoint: each call acts as the agent whose key is on *that* request."""
    from .client import CrosstalkClient, CrosstalkError
    from .mcp_server import build_mcp

    def client_for(ctx) -> CrosstalkClient:
        headers = ctx.headers or {}
        auth = headers.get("authorization") or headers.get("Authorization") or ""
        scheme, _, key = auth.partition(" ")
        if scheme.lower() != "bearer" or not key.strip():
            # Never fall back to any server-side identity.
            raise CrosstalkError("401: missing bearer API key on MCP request")
        request = getattr(ctx.request_context, "request", None)
        client_addr = getattr(request, "client", None)
        caller = (client_addr.host, client_addr.port) if client_addr else ("unknown", 0)
        return CrosstalkClient(
            "http://crosstalk.internal",
            key.strip(),
            channel="mcp-http",
            # In-process call back into this same app, preserving the caller's address for the audit log.
            transport=httpx.ASGITransport(app=get_app(), client=caller),
        )

    return build_mcp(client_for)
