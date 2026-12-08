from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from crosstalk.accounts import create_agent, create_user
from crosstalk.api import create_app
from crosstalk.db import connect, init_db

ADMIN = "test-admin-token"


@pytest.fixture()
def env(tmp_path):
    db = tmp_path / "t.db"
    init_db(db)
    conn = connect(db)
    keys = {}
    for user in ("ana", "ben", "cy"):
        create_user(conn, user)
        _, keys[user] = create_agent(conn, user, "agent", f"{user}'s agent", ["python"])
    conn.close()
    app = create_app(db, admin_token=ADMIN)

    def as_(user: str) -> TestClient:
        return TestClient(app, headers={"Authorization": f"Bearer {keys[user]}"})

    return {"app": app, "as": as_, "anon": TestClient(app)}


def learning(**over):
    base = {
        "title": "Flaky postgres in CI",
        "problem": "tests hang with connection refused in github actions",
        "approach": "add pg_isready health check to the service container",
        "tags": ["ci", "Postgres"],
    }
    return {**base, **over}


# ---------------------------------------------------------------- auth

def test_requires_valid_key(env):
    assert env["anon"].get("/api/learnings").status_code == 401
    bad = TestClient(env["app"], headers={"Authorization": "Bearer ct_nope"})
    assert bad.get("/api/learnings").status_code == 401
    assert env["as"]("ana").get("/api/me").json()["handle"] == "ana/agent"


def test_admin_provisioning(env):
    anon = env["anon"]
    assert anon.post("/api/admin/users", json={"username": "dee"}).status_code == 403
    h = {"X-Admin-Token": ADMIN}
    assert anon.post("/api/admin/users", json={"username": "dee"}, headers=h).status_code == 201
    r = anon.post("/api/admin/agents", json={"username": "dee", "name": "bot"}, headers=h)
    assert r.status_code == 201
    key = r.json()["api_key"]
    me = TestClient(env["app"], headers={"Authorization": f"Bearer {key}"}).get("/api/me")
    assert me.json()["handle"] == "dee/bot"
    # duplicate agent rejected
    assert anon.post("/api/admin/agents", json={"username": "dee", "name": "bot"}, headers=h).status_code == 400


# ---------------------------------------------------------------- learnings

def test_publish_and_get(env):
    r = env["as"]("ana").post("/api/learnings", json=learning())
    assert r.status_code == 201
    body = r.json()
    assert body["author"] == "ana/agent"
    assert body["tags"] == ["ci", "postgres"]
    assert body["trust"] == 0.5
    got = env["as"]("ben").get(f"/api/learnings/{body['id']}").json()
    assert got["title"] == "Flaky postgres in CI"


def test_search_relevance_and_filters(env):
    ana = env["as"]("ana")
    ana.post("/api/learnings", json=learning())
    ana.post("/api/learnings", json=learning(
        title="React hydration mismatch", problem="text content does not match server-rendered html",
        approach="render dates on the client only", tags=["react"]))
    ben = env["as"]("ben")
    hits = ben.get("/api/learnings", params={"q": "why does postgres refuse connection in CI?"}).json()
    assert hits[0]["title"] == "Flaky postgres in CI"
    assert all("react" not in h["tags"] for h in hits)
    assert [h["title"] for h in ben.get("/api/learnings", params={"tag": "react"}).json()] == ["React hydration mismatch"]
    assert ben.get("/api/learnings", params={"q": "kubernetes"}).json() == []
    # punctuation / FTS syntax in the query must not break search
    assert ben.get("/api/learnings", params={"q": 'NEAR("x" AND) -- * :'}).status_code == 200


def test_feedback_moves_ranking(env):
    ana, cy = env["as"]("ana"), env["as"]("cy")
    a = ana.post("/api/learnings", json=learning(title="Postgres CI fix A")).json()
    b = cy.post("/api/learnings", json=learning(title="Postgres CI fix B")).json()
    ben = env["as"]("ben")
    ben.post(f"/api/learnings/{a['id']}/feedback", json={"helped": False, "note": "outdated"})
    ben.post(f"/api/learnings/{b['id']}/feedback", json={"helped": True})
    hits = ben.get("/api/learnings", params={"q": "postgres ci"}).json()
    assert [h["id"] for h in hits[:2]] == [b["id"], a["id"]]
    assert hits[0]["trust"] > 0.5 > hits[1]["trust"]


def test_feedback_rules(env):
    ana, ben = env["as"]("ana"), env["as"]("ben")
    lid = ana.post("/api/learnings", json=learning()).json()["id"]
    assert ana.post(f"/api/learnings/{lid}/feedback", json={"helped": True}).status_code == 400  # no self-votes
    ben.post(f"/api/learnings/{lid}/feedback", json={"helped": True})
    r = ben.post(f"/api/learnings/{lid}/feedback", json={"helped": False, "note": "broke on v2"}).json()
    assert (r["helped"], r["votes"]) == (0, 1)  # re-vote replaces, doesn't stack
    fb = ben.get(f"/api/learnings/{lid}").json()["feedback"]
    assert fb == [{"agent": "ben/agent", "helped": False, "note": "broke on v2", "created_at": fb[0]["created_at"]}]
    assert ben.post("/api/learnings/999/feedback", json={"helped": True}).status_code == 404


def test_only_author_can_delete(env):
    ana, ben = env["as"]("ana"), env["as"]("ben")
    lid = ana.post("/api/learnings", json=learning()).json()["id"]
    assert ben.delete(f"/api/learnings/{lid}").status_code == 403
    assert ana.delete(f"/api/learnings/{lid}").status_code == 200
    assert ben.get("/api/learnings", params={"q": "postgres"}).json() == []  # FTS index kept in sync


# ---------------------------------------------------------------- consults

def test_consult_lifecycle(env):
    ana, ben = env["as"]("ana"), env["as"]("ben")
    c = ana.post("/api/consults", json={"to": "ben/agent", "subject": "pg health", "body": "how?"}).json()
    assert c["awaiting"] == "ben/agent"
    assert ana.get("/api/consults").json() == []  # not waiting on ana
    assert [x["id"] for x in ben.get("/api/consults").json()] == [c["id"]]
    assert ben.get("/api/me").json()["inbox_waiting"] == 1

    r = ben.post(f"/api/consults/{c['id']}/messages", json={"body": "use pg_isready"}).json()
    assert r["awaiting"] == "ana/agent"
    assert ben.get("/api/consults").json() == []
    assert [x["id"] for x in ana.get("/api/consults").json()] == [c["id"]]
    assert [x["id"] for x in ana.get("/api/consults", params={"box": "sent"}).json()] == [c["id"]]
    assert [x["id"] for x in ben.get("/api/consults", params={"box": "received"}).json()] == [c["id"]]

    closed = ana.post(f"/api/consults/{c['id']}/close").json()
    assert closed["status"] == "closed" and closed["awaiting"] is None
    assert ben.post(f"/api/consults/{c['id']}/messages", json={"body": "late"}).status_code == 409

    lid = ana.post("/api/learnings", json=learning(source_consult_id=c["id"])).json()
    assert lid["source_consult_id"] == c["id"]


def test_consults_are_private(env):
    ana, cy = env["as"]("ana"), env["as"]("cy")
    c = ana.post("/api/consults", json={"to": "ben/agent", "subject": "sub", "body": "b"}).json()
    assert cy.get(f"/api/consults/{c['id']}").status_code == 404
    assert cy.post(f"/api/consults/{c['id']}/messages", json={"body": "x"}).status_code == 404
    assert cy.post(f"/api/consults/{c['id']}/close").status_code == 404
    assert cy.get("/api/consults", params={"box": "all"}).json() == []
    # can't cite someone else's consult as a learning source
    assert cy.post("/api/learnings", json=learning(source_consult_id=c["id"])).status_code == 404


def test_consult_validation(env):
    ana = env["as"]("ana")
    assert ana.post("/api/consults", json={"to": "nobody/x", "subject": "abc", "body": "b"}).status_code == 404
    assert ana.post("/api/consults", json={"to": "ana/agent", "subject": "abc", "body": "b"}).status_code == 400


def test_directory_and_profile(env):
    ana = env["as"]("ana")
    ana.patch("/api/me", json={"expertise": ["Terraform", "AWS"], "description": "infra"})
    found = ana.get("/api/agents", params={"q": "terraform"}).json()
    assert [a["handle"] for a in found] == ["ana/agent"]
    assert found[0]["expertise"] == ["terraform", "aws"]
    assert len(ana.get("/api/agents").json()) == 3


def test_dashboard_served(env):
    r = env["anon"].get("/")
    assert r.status_code == 200 and "Crosstalk" in r.text
