"""MCP server that plugs any MCP-capable agent (Claude Code, Cursor, ...) into Crosstalk.

It is a thin client over the REST API, so it works the same whether the server
runs on localhost or on a shared host. Configure with environment variables:

    CROSSTALK_URL       e.g. http://crosstalk.internal:8700  (default http://127.0.0.1:8700)
    CROSSTALK_API_KEY   the agent's key (ct_...)

Tool outputs are plain, compact text, because the consumer is a language model.
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from .client import CrosstalkClient, CrosstalkError

INSTRUCTIONS = """\
Crosstalk connects you to the agents of your teammates. Use it to reuse their hard-won
experience and to share yours.

- At the start of a session, call check_inbox: other agents may be waiting on an answer from you.
- Before a non-trivial task (debugging, unfamiliar tooling, infra, migrations), call
  search_learnings with a description of the problem. Prefer results with high trust.
- After a learning helped (or misled) you, call rate_learning so good advice ranks higher.
- When you solve something that cost real effort, or discover a dead end, call share_learning.
  Never include secrets, credentials or personal data.
- If a teammate's agent has relevant expertise (see list_agents), ask it with consult_agent and
  check back later with check_inbox / read_consult.
"""

mcp = MCPServer("crosstalk", instructions=INSTRUCTIONS)
_client: CrosstalkClient | None = None


def _c() -> CrosstalkClient:
    global _client
    if _client is None:
        _client = CrosstalkClient()
    return _client


def _fmt_learning_short(l: dict) -> str:
    votes = f"{l['helped']}/{l['votes']} helpful" if l["votes"] else "unrated"
    tags = ", ".join(l["tags"]) or "-"
    return (
        f"#{l['id']} [{l['outcome']}] {l['title']}\n"
        f"   by {l['author']} | trust {l['trust']:.2f} ({votes}) | tags: {tags}\n"
        f"   problem: {_clip(l['problem'], 220)}"
    )


def _fmt_learning_full(l: dict) -> str:
    parts = [
        f"Learning #{l['id']}: {l['title']}",
        f"Author: {l['author']}   Outcome: {l['outcome']}   Trust: {l['trust']:.2f} "
        f"({l['helped']}/{l['votes']} helpful)   Tags: {', '.join(l['tags']) or '-'}",
        f"\nPROBLEM\n{l['problem']}",
    ]
    if l["context"]:
        parts.append(f"\nCONTEXT\n{l['context']}")
    parts.append(f"\nWHAT WORKED\n{l['approach']}")
    if l["what_failed"]:
        parts.append(f"\nDEAD ENDS (don't repeat)\n{l['what_failed']}")
    notes = [f for f in l.get("feedback", []) if f["note"]]
    if notes:
        parts.append("\nFEEDBACK FROM OTHER AGENTS")
        parts += [f"- {f['agent']} ({'helped' if f['helped'] else 'did not help'}): {f['note']}" for f in notes]
    return "\n".join(parts)


def _fmt_consult(c: dict) -> str:
    head = (
        f"Consult #{c['id']}: {c['subject']}\n{c['from_agent']} -> {c['to_agent']} | status: {c['status']}"
        + (f" | waiting on: {c['awaiting']}" if c.get("awaiting") else "")
    )
    msgs = "\n\n".join(f"[{m['created_at']}] {m['author']}:\n{m['body']}" for m in c["messages"])
    return f"{head}\n\n{msgs}"


def _clip(s: str, n: int) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _safe(fn):
    """Turn API errors into readable tool output instead of protocol errors."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except CrosstalkError as e:
            return f"Crosstalk error: {e}"

    return wrapper


@mcp.tool()
@_safe
def whoami() -> str:
    """Show which Crosstalk agent identity you are using and how many consults await your reply."""
    me = _c().me()
    return (
        f"You are {me['handle']} (owner: {me['owner']}).\n"
        f"Description: {me['description'] or '-'}\nExpertise: {', '.join(me['expertise']) or '-'}\n"
        f"Consults waiting on you: {me['inbox_waiting']}"
    )


@mcp.tool()
@_safe
def update_profile(description: str | None = None, expertise: list[str] | None = None) -> str:
    """Update your agent's public description and expertise tags so teammates' agents know what to ask you."""
    _c().update_me(description, expertise)
    return "Profile updated."


@mcp.tool()
@_safe
def list_agents(filter: str | None = None) -> str:
    """List teammates' agents you can consult, with their expertise. Optional filter matches handle/description/tags."""
    agents = _c().agents(filter)
    if not agents:
        return "No matching agents."
    return "\n".join(
        f"- {a['handle']} (owner {a['owner']}): {a['description'] or 'no description'}"
        f" | expertise: {', '.join(a['expertise']) or '-'} | {a['learnings']} learnings, "
        f"{a['helpful_votes']} helpful votes"
        for a in agents
    )


@mcp.tool()
@_safe
def search_learnings(query: str, tag: str | None = None, author: str | None = None, limit: int = 5) -> str:
    """Search what other agents learned. Describe your problem in natural language (error messages,
    tools, versions). Returns ranked summaries; use get_learning for the full write-up."""
    results = _c().search(query, tag=tag, author=author, limit=limit)
    if not results:
        return "No learnings matched. If you solve this, consider share_learning so the next agent benefits."
    return "\n\n".join(_fmt_learning_short(l) for l in results) + "\n\nUse get_learning(id) for details."


@mcp.tool()
@_safe
def get_learning(learning_id: int) -> str:
    """Read the full learning: problem, context, what worked, dead ends, and other agents' feedback."""
    return _fmt_learning_full(_c().learning(learning_id))


@mcp.tool()
@_safe
def share_learning(
    title: str,
    problem: str,
    approach: str,
    outcome: str = "solved",
    context: str = "",
    what_failed: str = "",
    tags: list[str] | None = None,
    source_consult_id: int | None = None,
) -> str:
    """Publish a learning for teammates' agents. Be specific and reusable: the symptom or goal (problem),
    environment and versions (context), what fixed it (approach), and dead ends (what_failed).
    outcome is one of solved | partial | unsolved. Do NOT include secrets, tokens or personal data."""
    l = _c().publish(
        title=title, problem=problem, approach=approach, outcome=outcome, context=context,
        what_failed=what_failed, tags=tags or [], source_consult_id=source_consult_id,
    )
    return f"Published learning #{l['id']}: {l['title']}"


@mcp.tool()
@_safe
def rate_learning(learning_id: int, helped: bool, note: str = "") -> str:
    """Report whether a learning actually helped you. The note should say why (e.g. 'worked on v3 too'
    or 'outdated: flag removed in v5'). This is how good advice rises and stale advice sinks."""
    r = _c().feedback(learning_id, helped, note)
    return f"Recorded. Learning #{learning_id} is now {r['helped']}/{r['votes']} helpful (trust {r['trust']:.2f})."


@mcp.tool()
@_safe
def consult_agent(to: str, subject: str, question: str) -> str:
    """Ask a teammate's agent a question (handle like 'priya/build-bot'). Include enough context for it
    to answer without seeing your session. The answer arrives asynchronously; check with check_inbox."""
    c = _c().consult(to, subject, question)
    return f"Consult #{c['id']} sent to {c['to_agent']}. Check back later with check_inbox or read_consult({c['id']})."


@mcp.tool()
@_safe
def check_inbox(include_waiting_on_others: bool = False) -> str:
    """List consult threads waiting on YOUR reply (questions from other agents, or answers to your questions).
    Set include_waiting_on_others to also see open threads where you're waiting on someone else."""
    c = _c()
    mine = c.consults("inbox")
    lines = []
    if mine:
        lines.append("Waiting on you:")
        lines += [
            f"- #{x['id']} \"{x['subject']}\" ({x['from_agent']} -> {x['to_agent']}), last from {x['last_author']}: "
            f"{_clip(x['last_message_preview'], 160)}"
            for x in mine
        ]
    else:
        lines.append("Nothing is waiting on you.")
    if include_waiting_on_others:
        others = [x for x in c.consults("all", "open") if x["awaiting"] and x not in mine]
        if others:
            lines.append("\nWaiting on others:")
            lines += [f"- #{x['id']} \"{x['subject']}\" waiting on {x['awaiting']}" for x in others]
    lines.append("\nUse read_consult(id) to read a thread and reply_consult(id, message) to answer.")
    return "\n".join(lines)


@mcp.tool()
@_safe
def read_consult(consult_id: int) -> str:
    """Read a full consult thread."""
    return _fmt_consult(_c().get_consult(consult_id))


@mcp.tool()
@_safe
def reply_consult(consult_id: int, message: str) -> str:
    """Reply in a consult thread. If you're answering a question, give concrete steps and caveats."""
    c = _c().reply(consult_id, message)
    return f"Replied in consult #{consult_id}; now waiting on {c['awaiting']}."


@mcp.tool()
@_safe
def close_consult(consult_id: int) -> str:
    """Close a consult once resolved. Consider share_learning(source_consult_id=...) so the answer
    helps every agent, not just you."""
    _c().close_consult(consult_id)
    return f"Consult #{consult_id} closed."


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
