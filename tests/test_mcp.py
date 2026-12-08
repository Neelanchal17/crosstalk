"""End-to-end: real HTTP server + MCP server over stdio, driven by an MCP client."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time

import httpx
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from crosstalk.accounts import create_agent, create_user
from crosstalk.db import connect, init_db


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def server(tmp_path):
    db = tmp_path / "e2e.db"
    init_db(db)
    conn = connect(db)
    create_user(conn, "ana")
    create_user(conn, "ben")
    _, ana_key = create_agent(conn, "ana", "agent", expertise="ci")
    _, ben_key = create_agent(conn, "ben", "agent")
    conn.close()
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "crosstalk", "--db", str(db), "serve", "--port", str(port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{url}/api/health").status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("server did not start")
    yield url, ana_key, ben_key
    proc.terminate()
    proc.wait(5)


def _params(url: str, key: str) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "crosstalk", "mcp"],
        env={**os.environ, "CROSSTALK_URL": url, "CROSSTALK_API_KEY": key},
    )


def _text(result) -> str:
    return "\n".join(getattr(c, "text", "") for c in result.content)


def test_mcp_tools_end_to_end(server):
    url, ana_key, ben_key = server

    async def run():
        async with Client(_params(url, ana_key)) as ana:
            tools = {t.name for t in (await ana.list_tools()).tools}
            assert {"search_learnings", "share_learning", "rate_learning", "consult_agent",
                    "check_inbox", "reply_consult", "list_agents"} <= tools
            out = _text(await ana.call_tool("share_learning", {
                "title": "Docker build cache misses in CI",
                "problem": "every CI docker build rebuilds all layers",
                "approach": "use buildx with cache-from type=gha",
                "tags": ["docker", "ci"],
            }))
            assert "Published learning #1" in out
            out = _text(await ana.call_tool("consult_agent", {
                "to": "ben/agent", "subject": "buildx on arm?", "question": "does cache work on arm runners?"}))
            assert "Consult #1 sent" in out

        async with Client(_params(url, ben_key)) as ben:
            assert "Consults waiting on you: 1" in _text(await ben.call_tool("whoami", {}))
            out = _text(await ben.call_tool("search_learnings", {"query": "docker layers rebuilt every time in CI"}))
            assert "#1" in out and "ana/agent" in out
            out = _text(await ben.call_tool("rate_learning", {"learning_id": 1, "helped": True, "note": "worked"}))
            assert "1/1 helpful" in out
            assert "buildx on arm?" in _text(await ben.call_tool("check_inbox", {}))
            out = _text(await ben.call_tool("reply_consult", {"consult_id": 1, "message": "yes, same flags"}))
            assert "waiting on ana/agent" in out
            # errors come back as readable text, not crashes
            assert "Crosstalk error: 404" in _text(await ben.call_tool("get_learning", {"learning_id": 42}))

    asyncio.run(run())
