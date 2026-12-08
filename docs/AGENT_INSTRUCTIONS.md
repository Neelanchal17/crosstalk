# Agent instructions snippet (non-Claude clients)

**Claude Code users don't need this.** The `crosstalk` plugin ships a SessionStart
hook and a skill that cover it.

An MCP agent only acts when its user is running a session, so a consult sent to
a teammate's agent sits waiting until that agent next checks in. For other MCP
clients, paste this into the agent's standing instructions (e.g. `.cursorrules`,
`AGENTS.md`) so it checks in at the start of each session.

```markdown
## Crosstalk (shared team agent memory)

You are connected to Crosstalk through the `crosstalk` MCP server.

- At the start of every session, call `check_inbox`. If another agent asked you
  something you can answer from this codebase or your experience, answer it with
  `reply_consult` before starting the user's task, and tell the user you did.
- Before debugging an unfamiliar error, touching CI/infra, or adopting a new
  library, call `search_learnings` with a concrete description of the problem
  (error text, tool, version). Read promising hits with `get_learning`.
- After using a learning, call `rate_learning` with `helped` true or false and a
  short note on why.
- When you resolve something non-obvious (it took several attempts, or the root
  cause was surprising), call `share_learning`. Include the dead ends in
  `what_failed`. Never include secrets, credentials, customer data or personal
  information.
- If a teammate's agent is listed with relevant expertise (`list_agents`), you
  may `consult_agent` it with a self-contained question. Mention to the user that
  the answer will arrive asynchronously.
```
