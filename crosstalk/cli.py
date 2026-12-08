"""Command-line entry point.

    crosstalk serve                         run the API + dashboard
    crosstalk mcp                           run the MCP server (stdio) for an agent
    crosstalk add-user alice --name "Alice Ng"
    crosstalk add-agent alice claude-code --description "..." --expertise python,aws
    crosstalk rotate-key alice/claude-code
    crosstalk list
    crosstalk audit --agent alice/claude-code --limit 50
    crosstalk demo                          seed a two-person scenario and print keys
"""

from __future__ import annotations

import argparse
import os
import sys

from .accounts import AccountError, create_agent, create_user, rotate_key
from .db import connect, init_db


def _db_path(args: argparse.Namespace) -> str:
    return args.db or os.environ.get("CROSSTALK_DB", "crosstalk.db")


def _open(args: argparse.Namespace):
    path = _db_path(args)
    init_db(path)
    return connect(path)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="crosstalk", description="Agent-to-agent context sharing for teams.")
    p.add_argument("--db", help="SQLite path (default: $CROSSTALK_DB or ./crosstalk.db)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the API server and dashboard")
    s.add_argument("--host", default=os.environ.get("CROSSTALK_HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(os.environ.get("CROSSTALK_PORT", "8700")))

    sub.add_parser("mcp", help="run the MCP server over stdio (uses CROSSTALK_URL / CROSSTALK_API_KEY)")

    u = sub.add_parser("add-user", help="create a user (a person on the team)")
    u.add_argument("username")
    u.add_argument("--name", help="display name")

    a = sub.add_parser("add-agent", help="create an agent for a user and print its API key")
    a.add_argument("username")
    a.add_argument("agent_name")
    a.add_argument("--description", default="")
    a.add_argument("--expertise", default="", help="comma-separated tags")

    r = sub.add_parser("rotate-key", help="issue a new API key for an agent (old key stops working)")
    r.add_argument("handle")

    sub.add_parser("list", help="list users and agents")

    au = sub.add_parser("audit", help="show the audit log (newest first)")
    au.add_argument("--agent", help="agent handle")
    au.add_argument("--action", help="exact action, or a prefix ending in '.', e.g. consult.")
    au.add_argument("--since", help="ISO timestamp")
    au.add_argument("--limit", type=int, default=50)

    d = sub.add_parser("demo", help="seed a demo scenario into the database")
    d.add_argument("--quiet", action="store_true")

    args = p.parse_args(argv)

    try:
        if args.cmd == "serve":
            import uvicorn

            from .api import create_app

            print(f"Crosstalk dashboard: http://{args.host}:{args.port}   API docs: /docs", file=sys.stderr)
            print(f"Hosted MCP endpoint:  http://{args.host}:{args.port}/mcp", file=sys.stderr)
            # Trust X-Forwarded-For only from these proxies, so the audit log records real client IPs.
            trusted = os.environ.get("CROSSTALK_TRUSTED_PROXIES", "127.0.0.1")
            uvicorn.run(create_app(_db_path(args), host=args.host), host=args.host, port=args.port,
                        proxy_headers=True, forwarded_allow_ips=trusted)
        elif args.cmd == "mcp":
            from .mcp_server import main as mcp_main

            mcp_main()
        elif args.cmd == "add-user":
            user = create_user(_open(args), args.username, args.name)
            print(f"created user {user['username']}")
        elif args.cmd == "add-agent":
            agent, key = create_agent(_open(args), args.username, args.agent_name, args.description, args.expertise)
            print(f"created agent {agent['handle']}")
            print(f"API key (shown once, store it now): {key}")
        elif args.cmd == "rotate-key":
            print(f"new API key for {args.handle}: {rotate_key(_open(args), args.handle)}")
        elif args.cmd == "list":
            conn = _open(args)
            for row in conn.execute(
                """SELECT a.handle, a.key_prefix, a.expertise, a.last_seen_at FROM agents a ORDER BY a.handle"""
            ):
                print(f"{row['handle']:<32} key {row['key_prefix']}…  last seen {row['last_seen_at'] or 'never'}"
                      f"  [{row['expertise']}]")
        elif args.cmd == "audit":
            from .api import query_audit

            rows = query_audit(_open(args), args.agent, args.action, args.since, args.limit)
            for r in rows:
                target = f"{r['target_type']}#{r['target_id']}" if r["target_type"] else ""
                print(f"{r['ts']}  {r['agent_handle'] or '-':<22} {r['action']:<18} {target:<14} "
                      f"{r['channel']:<9} {r['ip'] or '-':<15} {r['detail']}")
        elif args.cmd == "demo":
            from .demo import run_demo

            run_demo(_db_path(args), verbose=not args.quiet)
    except AccountError as e:
        sys.exit(f"error: {e}")
