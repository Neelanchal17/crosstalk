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
