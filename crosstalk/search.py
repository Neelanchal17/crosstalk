"""Learning search and ranking.

Ranking = text relevance x trust.

* Relevance comes from SQLite FTS5 ``bm25`` with per-column weights (title and
  tags count more than free-form context). Queries are natural language: each
  word becomes a quoted term joined with OR, so a long problem description still
  matches and documents covering more of the words rank higher.
* Trust is a Laplace-smoothed helpfulness rate from other agents' feedback:
  ``(helped + 1) / (votes + 2)``. A learning with no votes has trust 0.5.
* Relevance is normalised so the best text match in a result set is 1.0.
* Final score = relevance x (0.5 + trust). An unrated learning keeps its raw
  relevance (multiplier 1.0); a consistently helpful one can reach ~1.5x; one
  that keeps failing other agents sinks toward 0.5x but never disappears, since
  "this did not work for us" is itself useful context.
"""

from __future__ import annotations

import re
import sqlite3

# bm25 column weights: title, problem, context, approach, what_failed, tags
_WEIGHTS = (4.0, 2.0, 0.75, 1.5, 1.0, 3.0)
_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "from", "how", "i", "in", "is",
    "it", "of", "on", "or", "that", "the", "this", "to", "was", "we", "what", "when", "with", "my",
    "our", "you", "do", "does", "can", "not", "no", "get", "got", "into", "after", "while",
}
_WORD_RE = re.compile(r"[\w][\w.+#-]*", re.UNICODE)


def build_match_query(text: str) -> str | None:
    words: list[str] = []
    for w in _WORD_RE.findall(text.lower()):
        w = w.strip(".-")
        if len(w) < 2 or w in _STOPWORDS or w in words:
            continue
        words.append(w)
    if not words:
        return None
    return " OR ".join('"' + w.replace('"', "") + '"' for w in words[:32])


def trust(helped: int, votes: int) -> float:
    return (helped + 1) / (votes + 2)


LEARNING_COLUMNS = """
    l.id, l.title, l.problem, l.context, l.approach, l.what_failed, l.outcome, l.tags,
    l.source_consult_id, l.created_at, a.handle AS author, a.id AS author_id,
    COALESCE(f.helped, 0) AS helped, COALESCE(f.votes, 0) AS votes
"""

FEEDBACK_JOIN = """
    LEFT JOIN (
        SELECT learning_id, SUM(helped) AS helped, COUNT(*) AS votes
        FROM feedback GROUP BY learning_id
    ) f ON f.learning_id = l.id
"""


def search_learnings(
    conn: sqlite3.Connection,
    query: str | None = None,
    tag: str | None = None,
    author: str | None = None,
    limit: int = 10,
) -> list[dict]:
    where: list[str] = []
    params: list = []
    if tag:
        where.append("(',' || l.tags || ',') LIKE ?")
        params.append(f"%,{tag.strip().lower()},%")
    if author:
        where.append("a.handle = ?")
        params.append(author.strip().lower())

    match = build_match_query(query) if query else None
    if match:
        weights = ", ".join(str(w) for w in _WEIGHTS)
        sql = f"""
            SELECT {LEARNING_COLUMNS}, -bm25(learnings_fts, {weights}) AS relevance
            FROM learnings_fts
            JOIN learnings l ON l.id = learnings_fts.rowid
            JOIN agents a ON a.id = l.agent_id
            {FEEDBACK_JOIN}
            WHERE learnings_fts MATCH ? {"AND " + " AND ".join(where) if where else ""}
        """
        rows = conn.execute(sql, [match, *params]).fetchall()
    else:
        sql = f"""
            SELECT {LEARNING_COLUMNS}, 1.0 AS relevance
            FROM learnings l JOIN agents a ON a.id = l.agent_id
            {FEEDBACK_JOIN}
            {"WHERE " + " AND ".join(where) if where else ""}
        """
        rows = conn.execute(sql, params).fetchall()

    # bm25 magnitudes depend on corpus size (tiny corpora give tiny numbers), so
    # relevance is normalised to the best match in this result set: 1.0 = best.
    top = max((r["relevance"] for r in rows), default=1.0) or 1.0
    results = []
    for r in rows:
        d = dict(r)
        d["tags"] = [t for t in d["tags"].split(",") if t]
        t = trust(d["helped"], d["votes"])
        d["trust"] = round(t, 3)
        d["relevance"] = round(max(d["relevance"], 0.0) / top, 4)
        d["score"] = round(d["relevance"] * (0.5 + t), 4)
        results.append(d)

    if match:
        results.sort(key=lambda d: d["score"], reverse=True)
    else:
        results.sort(key=lambda d: (d["created_at"], d["id"]), reverse=True)  # browse = newest first
    return results[: max(1, min(limit, 50))]


# ---------------------------------------------------------------- consult support

def _terms(text: str) -> list[str]:
    q = build_match_query(text)
    return [t.strip('"') for t in q.split(" OR ")] if q else []


def _coverage(terms: list[str], learning: dict) -> int:
    """How many distinct query terms start a word in a learning's title, problem, approach or tags.

    Matching at a word start (not anywhere) stops short terms like "ci" from counting inside
    "specific" or "efficient"; "hang" still matches "hangs".
    """
    tags = learning["tags"] if isinstance(learning["tags"], list) else learning["tags"].split(",")
    hay = " ".join([learning["title"], learning["problem"], learning["approach"], " ".join(tags)]).lower()
    return sum(1 for t in terms if re.search(rf"(?<![\w]){re.escape(t)}", hay))


def _needed(terms: list[str]) -> int:
    return max(2, -(-len(terms) // 5))  # ceil(len / 5), at least 2


def covers(text: str, learning: dict) -> bool:
    """Whether a learning shares enough distinct terms with `text` to count as being about the same thing."""
    terms = _terms(text)
    return bool(terms) and _coverage(terms, learning) >= _needed(terms)


def related_learnings(
    conn: sqlite3.Connection, text: str, exclude_agent_id: int | None = None, limit: int = 3
) -> list[dict]:
    """Shared learnings that look like they already cover `text` (a consult's subject + question).

    Search ORs every word together, so by itself almost any learning sharing one common word
    would match. A learning only counts as related when it shares a meaningful number of
    distinct terms with the question: at least 2, and at least a fifth of them.
    """
    terms = _terms(text)
    if not terms:
        return []
    needed = _needed(terms)
    out = []
    for d in search_learnings(conn, text, limit=50):
        if exclude_agent_id is not None and d["author_id"] == exclude_agent_id:
            continue
        if _coverage(terms, d) >= needed:
            out.append(d)
        if len(out) >= limit:
            break
    return out


def suggest_agents(
    conn: sqlite3.Connection, query: str, exclude_agent_id: int | None = None, limit: int = 5
) -> list[dict]:
    """Rank agents by evidence that they know about `query`, using public signals only.

    * Learnings they published that match the query, weighted by relevance x trust, so a learning
      other agents found helpful counts for more than an unrated one.
    * Their declared expertise tags, as a smaller bonus: self-description is cheap and goes stale.

    Consult threads are private to their two participants, so they are deliberately not used.
    """
    terms = _terms(query)
    if not terms:
        return []
    by_agent: dict[int, dict] = {}

    def entry(agent_id: int) -> dict:
        return by_agent.setdefault(agent_id, {"agent_id": agent_id, "score": 0.0, "evidence": [], "matched_tags": []})

    for d in search_learnings(conn, query, limit=50):
        if d["author_id"] == exclude_agent_id:
            continue
        e = entry(d["author_id"])
        e["score"] += d["score"]
        if len(e["evidence"]) < 3:
            votes = f"{d['helped']}/{d['votes']} helpful" if d["votes"] else "unrated"
            e["evidence"].append({"learning_id": d["id"], "title": d["title"], "votes": votes})

    for row in conn.execute("SELECT id, expertise FROM agents"):
        if row["id"] == exclude_agent_id:
            continue
        tags = [t for t in row["expertise"].split(",") if t]
        matched = [t for t in tags if any(t == w or w in t.split("-") for w in terms)]
        if matched:
            e = entry(row["id"])
            e["matched_tags"] = matched
            e["score"] += 0.5 * len(matched)

    ranked = sorted(by_agent.values(), key=lambda e: e["score"], reverse=True)[: max(1, min(limit, 20))]
    for e in ranked:
        e["score"] = round(e["score"], 3)
    return ranked


def learned_tags(conn: sqlite3.Connection, agent_id: int, limit: int = 5) -> list[str]:
    """Most frequent tags on an agent's published learnings: expertise inferred from what it actually did."""
    counts: dict[str, int] = {}
    for row in conn.execute("SELECT tags FROM learnings WHERE agent_id = ?", (agent_id,)):
        for t in row["tags"].split(","):
            if t:
                counts[t] = counts.get(t, 0) + 1
    return [t for t, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]
