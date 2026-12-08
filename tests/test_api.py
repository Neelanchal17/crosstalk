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

    return {"app": app, "as": as_, "anon": TestClient(app), "db": db, "keys": keys}


ASK = {"tried": "checked the shared learnings and the service docs", "user_confirmed": True}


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
    c = ana.post("/api/consults", json={**ASK, "to": "ben/agent", "subject": "pg health", "body": "how?"}).json()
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
    c = ana.post("/api/consults", json={**ASK, "to": "ben/agent", "subject": "sub", "body": "b"}).json()
    assert cy.get(f"/api/consults/{c['id']}").status_code == 404
    assert cy.post(f"/api/consults/{c['id']}/messages", json={"body": "x"}).status_code == 404
    assert cy.post(f"/api/consults/{c['id']}/close").status_code == 404
    assert cy.get("/api/consults", params={"box": "all"}).json() == []
    # can't cite someone else's consult as a learning source
    assert cy.post("/api/learnings", json=learning(source_consult_id=c["id"])).status_code == 404


def test_consult_validation(env):
    ana = env["as"]("ana")
    assert ana.post("/api/consults", json={**ASK, "to": "nobody/x", "subject": "abc", "body": "b"}).status_code == 404
    assert ana.post("/api/consults", json={**ASK, "to": "ana/agent", "subject": "abc", "body": "b"}).status_code == 400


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


# ---------------------------------------------------------------- safeguards

SECRET = "postgres://app:hunter22@db.internal/main"


def test_writes_are_redacted_before_storage(env, tmp_path):
    ana, ben = env["as"]("ana"), env["as"]("ben")
    l = ana.post("/api/learnings", json=learning(context=f"dsn {SECRET}")).json()
    assert l["redactions"] == 1 and "hunter22" not in l["context"]
    assert "hunter22" not in ben.get(f"/api/learnings/{l['id']}").json()["context"]
    c = ana.post("/api/consults", json={**ASK, "to": "ben/agent", "subject": "creds?",
                                        "body": "token ghp_" + "a" * 36}).json()
    assert c["redactions"] == 1
    r = ben.post(f"/api/consults/{c['id']}/messages", json={"body": "use password=letmein123"}).json()
    assert r["redactions"] == 1
    fb = ben.post(f"/api/learnings/{l['id']}/feedback", json={"helped": True, "note": SECRET}).json()
    assert fb["redactions"] == 1
    raw = (tmp_path / "t.db").read_bytes() + (
        (tmp_path / "t.db-wal").read_bytes() if (tmp_path / "t.db-wal").exists() else b"")
    for secret in (b"hunter22", b"ghp_aaaa", b"letmein123"):
        assert secret not in raw


def test_api_keys_never_stored_in_plain_text(env, tmp_path):
    raw = (tmp_path / "t.db").read_bytes() + (
        (tmp_path / "t.db-wal").read_bytes() if (tmp_path / "t.db-wal").exists() else b"")
    import re
    assert not re.search(rb"ct_[A-Za-z0-9_-]{20,}", raw)


def test_audit_log(env):
    ana, ben = env["as"]("ana"), env["as"]("ben")
    anon = env["anon"]
    lid = ana.post("/api/learnings", json=learning()).json()["id"]
    ben.get("/api/learnings", params={"q": f"leaked {SECRET}"})
    ben.get(f"/api/learnings/{lid}")
    c = ana.post("/api/consults", json={**ASK, "to": "ben/agent", "subject": "secret plan", "body": "very private body"}).json()
    ben.get(f"/api/consults/{c['id']}", headers={"X-Crosstalk-Channel": "dashboard"})
    TestClient(env["app"], headers={"Authorization": "Bearer ct_wrongwrongwrong"}).get("/api/me")

    assert anon.get("/api/admin/audit").status_code == 403
    assert anon.get("/api/admin/audit", headers={"X-Admin-Token": "nope"}).status_code == 403
    log = anon.get("/api/admin/audit", headers={"X-Admin-Token": ADMIN}).json()
    actions = [(e["agent_handle"], e["action"]) for e in log]
    for expected in [("ana/agent", "learning.publish"), ("ben/agent", "learning.search"),
                     ("ben/agent", "learning.read"), ("ana/agent", "consult.create"),
                     ("ben/agent", "consult.read"), (None, "auth.failed")]:
        assert expected in actions
    blob = str(log)
    assert "hunter22" not in blob            # search queries are redacted
    assert "very private body" not in blob   # bodies are never logged
    assert "ct_wrongwrongwrong" not in blob  # only the key prefix is logged
    read = next(e for e in log if e["action"] == "consult.read")
    assert read["channel"] == "dashboard" and read["target_id"] == c["id"]
    only_ben = anon.get("/api/admin/audit", params={"agent": "ben/agent", "action": "learning."},
                        headers={"X-Admin-Token": ADMIN}).json()
    assert {e["action"] for e in only_ben} == {"learning.search", "learning.read"}


def test_session_brief(env):
    ana, ben = env["as"]("ana"), env["as"]("ben")
    assert "No consults are waiting on you." in ben.get("/api/session-brief").text
    ana.post("/api/consults", json={**ASK, "to": "ben/agent", "subject": "pg health", "body": "how do you check it?"})
    r = ben.get("/api/session-brief")
    assert r.headers["content-type"].startswith("text/plain")
    assert "ben/agent" in r.text and '#1 "pg health" with ana/agent' in r.text
    assert env["anon"].get("/api/session-brief").status_code == 401


# ---------------------------------------------------------------- consult guardrails

PG_QUESTION = {"to": "ben/agent", "subject": "postgres connection refused in github actions",
               "body": "our ci tests hang with connection refused talking to the postgres service container"}


def test_consult_blocked_while_a_shared_learning_may_answer_it(env):
    ana, cy = env["as"]("ana"), env["as"]("cy")
    # ana's own learning on the topic doesn't count: she wrote it, so she has seen it
    ana.post("/api/learnings", json=learning())
    lid = cy.post("/api/learnings", json=learning(title="Postgres refused connections in CI")).json()["id"]
    r = ana.post("/api/consults", json={**ASK, **PG_QUESTION})
    assert r.status_code == 409 and f"#{lid}" in r.json()["detail"]
    assert env["as"]("ben").get("/api/consults").json() == []  # nothing was sent
    # after reading it and finding it doesn't help, the agent says so and can ask
    r = ana.post("/api/consults", json={**ASK, **PG_QUESTION, "checked_learning_ids": [lid]})
    assert r.status_code == 201
    # an unrelated question is not blocked by that learning
    other = {**ASK, "to": "cy/agent", "subject": "react hydration warning", "body": "text content mismatch on dates"}
    assert ana.post("/api/consults", json=other).status_code == 201


def test_follow_up_on_the_recipients_learning(env):
    ana, cy = env["as"]("ana"), env["as"]("cy")
    lid = cy.post("/api/learnings", json=learning()).json()["id"]
    ask = {**ASK, **PG_QUESTION, "to": "cy/agent", "follow_up_learning_id": lid}
    c = ana.post("/api/consults", json=ask).json()
    assert c["messages"][0]["body"].startswith(f"Follow-up on your learning #{lid}: Flaky postgres in CI")
    assert "Already tried:\nchecked the shared learnings" in c["messages"][0]["body"]
    # the learning must belong to the agent being asked
    r = ana.post("/api/consults", json={**ask, "to": "ben/agent"})
    assert r.status_code == 400 and "not a learning written by ben/agent" in r.json()["detail"]


def test_dry_run_previews_and_stores_nothing(env):
    ana, cy = env["as"]("ana"), env["as"]("cy")
    lid = cy.post("/api/learnings", json=learning()).json()["id"]
    draft = {"tried": "restarted the job twice, same hang", **PG_QUESTION}
    p = ana.post("/api/consults", json={**draft, "dry_run": True}).json()
    assert p["ready"] is False and [r["id"] for r in p["related_learnings"]] == [lid]
    assert p["to"] == "ben/agent" and p["message"].endswith("Already tried:\nrestarted the job twice, same hang")
    p = ana.post("/api/consults", json={**draft, "dry_run": True, "checked_learning_ids": [lid]}).json()
    assert p["ready"] is True and p["related_learnings"][0]["checked"] is True
    assert ana.get("/api/consults", params={"box": "all"}).json() == []
    # sending for real still needs the user's go-ahead
    r = ana.post("/api/consults", json={**draft, "checked_learning_ids": [lid]})
    assert r.status_code == 400 and "user_confirmed" in r.json()["detail"]
    log = env["anon"].get("/api/admin/audit", params={"action": "consult."}, headers={"X-Admin-Token": ADMIN}).json()
    assert {e["action"] for e in log} == {"consult.preview"}


def test_user_confirmation_can_be_turned_off(env):
    from crosstalk.api import ConsultPolicy

    app = create_app(env["db"], admin_token=ADMIN, consult_policy=ConsultPolicy(require_user_confirmation=False))
    ana = TestClient(app, headers={"Authorization": f"Bearer {env['keys']['ana']}"})
    r = ana.post("/api/consults", json={**PG_QUESTION, "tried": "restarted the job twice, same hang"})
    assert r.status_code == 201


def test_tried_is_required(env):
    ana = env["as"]("ana")
    assert ana.post("/api/consults", json={**PG_QUESTION, "user_confirmed": True}).status_code == 422
    assert ana.post("/api/consults", json={**PG_QUESTION, "user_confirmed": True, "tried": "nothing"}).status_code == 422


def test_consult_limits(env):
    from crosstalk.api import ConsultPolicy

    policy = ConsultPolicy(max_open=2, max_open_per_recipient=1, max_per_day=3)
    app = create_app(env["db"], admin_token=ADMIN, consult_policy=policy)
    ana = TestClient(app, headers={"Authorization": f"Bearer {env['keys']['ana']}"})

    def ask(to: str, n: int):
        return ana.post("/api/consults", json={**ASK, "to": to, "subject": f"question {n}", "body": f"body {n}"})

    first = ask("ben/agent", 1)
    assert first.status_code == 201
    r = ask("ben/agent", 2)
    assert r.status_code == 429 and "open consults with ben/agent" in r.json()["detail"]
    assert ask("cy/agent", 3).status_code == 201
    ana.post(f"/api/consults/{first.json()['id']}/close")
    r = ask("ben/agent", 4)  # #1 is closed, so ben has a free slot; this is the 2nd open and 3rd today
    assert r.status_code == 201
    r = ask("ben/agent", 5)
    assert r.status_code == 429
    detail = r.json()["detail"]
    assert "2 open consults (limit 2)" in detail and "daily limit reached: 3" in detail
    # rejected attempts are not counted and nothing extra was stored
    assert len(ana.get("/api/consults", params={"box": "sent"}).json()) == 3


def test_suggest_ranks_on_public_evidence(env):
    ana, ben, cy = env["as"]("ana"), env["as"]("ben"), env["as"]("cy")
    lid = cy.post("/api/learnings", json=learning()).json()["id"]
    ana.post(f"/api/learnings/{lid}/feedback", json={"helped": True})
    ben.patch("/api/me", json={"expertise": ["postgres"]})
    ana.post("/api/learnings", json=learning(title="ana's own postgres note"))

    got = ana.get("/api/agents/suggest", params={"q": "postgres connection refused in ci"}).json()
    assert [a["handle"] for a in got] == ["cy/agent", "ben/agent"]  # evidence beats self-description; never yourself
    assert got[0]["evidence"] == [{"learning_id": lid, "title": "Flaky postgres in CI", "votes": "1/1 helpful"}]
    assert got[1]["evidence"] == [] and got[1]["matched_expertise"] == ["postgres"]
    assert got[0]["last_seen_at"]


def test_suggest_never_uses_private_consults(env):
    ana, ben, cy = env["as"]("ana"), env["as"]("ben"), env["as"]("cy")
    c = ana.post("/api/consults", json={**ASK, "to": "ben/agent", "subject": "kubernetes ingress timeouts",
                                        "body": "ingress returns 504 after 60 seconds"}).json()
    ben.post(f"/api/consults/{c['id']}/messages", json={"body": "raise proxy-read-timeout on the ingress"})
    assert cy.get("/api/agents/suggest", params={"q": "kubernetes ingress timeouts"}).json() == []
    assert "kubernetes" not in str(cy.get("/api/agents").json())


def test_directory_shows_what_agents_published(env):
    cy = env["as"]("cy")
    cy.post("/api/learnings", json=learning())
    cy.post("/api/learnings", json=learning(title="Another CI note", tags=["ci", "docker"]))
    agents = {a["handle"]: a for a in cy.get("/api/agents").json()}
    assert agents["cy/agent"]["learned_tags"] == ["ci", "docker", "postgres"]
    assert agents["ben/agent"]["learned_tags"] == []
    assert [a["handle"] for a in cy.get("/api/agents", params={"q": "docker"}).json()] == ["cy/agent"]


def test_session_brief_explains_when_to_consult(env):
    text = env["as"]("ben").get("/api/session-brief").text
    assert "Only consult another agent when search_learnings found nothing" in text
    assert "find_experts" in text


def test_follow_up_must_be_about_the_question(env):
    """Any learning the recipient wrote must not become a key that skips the search check."""
    ana, cy = env["as"]("ana"), env["as"]("cy")
    lid = cy.post("/api/learnings", json=learning()).json()["id"]  # about postgres in CI
    r = ana.post("/api/consults", json={**ASK, "to": "cy/agent", "follow_up_learning_id": lid,
                                        "subject": "kubernetes ingress timeouts", "body": "ingress returns 504"})
    assert r.status_code == 400 and "doesn't look related" in r.json()["detail"]


def test_short_terms_only_match_whole_words():
    from crosstalk.search import covers

    note = {"title": "Specific efficient builds", "problem": "slow", "approach": "be efficient", "tags": []}
    assert not covers("ci efficient", note)  # "ci" must not match inside "specific"/"efficient"
    assert covers("efficient builds", note)
