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
        env={**os.environ, "CROSSTALK_ADMIN_TOKEN": "e2e-admin"},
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
            ask = {"to": "ben/agent", "subject": "buildx on arm?", "question": "does cache work on arm runners?",
                   "tried": "ran the gha cache config on an arm runner; cache never hits"}
            # without user_confirmed it's a preview: nothing is sent
            out = _text(await ana.call_tool("consult_agent", ask))
            assert "PREVIEW (nothing sent yet)" in out and "Ready to send" in out and "Already tried:" in out
            assert "buildx" not in _text(await ana.call_tool("check_inbox", {"include_waiting_on_others": True}))
            out = _text(await ana.call_tool("consult_agent", {**ask, "user_confirmed": True}))
            assert "Consult #1 sent" in out and "last active" in out

        async with Client(_params(url, ben_key)) as ben:
            assert "Consults waiting on you: 1" in _text(await ben.call_tool("whoami", {}))
            out = _text(await ben.call_tool("search_learnings", {"query": "docker layers rebuilt every time in CI"}))
            assert "#1" in out and "ana/agent" in out
            out = _text(await ben.call_tool("find_experts", {"problem": "docker build cache in CI"}))
            assert out.startswith("- ana/agent") and "wrote #1 Docker build cache misses in CI" in out
            out = _text(await ben.call_tool("rate_learning", {"learning_id": 1, "helped": True, "note": "worked"}))
            assert "1/1 helpful" in out
            assert "buildx on arm?" in _text(await ben.call_tool("check_inbox", {}))
            out = _text(await ben.call_tool("reply_consult", {"consult_id": 1, "message": "yes, same flags"}))
            assert "waiting on ana/agent" in out
            # errors come back as readable text, not crashes
            assert "Crosstalk error: 404" in _text(await ben.call_tool("get_learning", {"learning_id": 42}))

    asyncio.run(run())


# ---------------------------------------------------------------- hosted MCP (streamable HTTP at /mcp)

def _http_client(url: str, key: str):
    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    hc = httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}, timeout=30)
    return hc, Client(streamable_http_client(f"{url}/mcp", http_client=hc))


def test_hosted_mcp_rejects_missing_or_bad_key(server):
    url, _, _ = server
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    assert httpx.post(f"{url}/mcp", json=init).status_code == 401
    r = httpx.post(f"{url}/mcp", json=init, headers={"Authorization": "Bearer ct_not_a_real_key_123456"})
    assert r.status_code == 401


def test_hosted_mcp_acts_as_the_calling_agent(server):
    url, ana_key, ben_key = server

    async def run():
        ana_hc, ana = _http_client(url, ana_key)
        ben_hc, ben = _http_client(url, ben_key)
        async with ana_hc, ben_hc, ana, ben:
            tools = {t.name for t in (await ana.list_tools()).tools}
            assert {"search_learnings", "share_learning", "consult_agent", "check_inbox"} <= tools
            # interleave calls: identity must come from each request, never from shared state
            assert "You are ana/agent" in _text(await ana.call_tool("whoami", {}))
            assert "You are ben/agent" in _text(await ben.call_tool("whoami", {}))
            assert "You are ana/agent" in _text(await ana.call_tool("whoami", {}))

            out = _text(await ana.call_tool("share_learning", {
                "title": "Hosted MCP learning", "problem": "flaky websocket reconnects behind proxy",
                "approach": "raise proxy idle timeout to 3600s; db at postgres://u:pw12345@h/db",
            }))
            assert "Published learning #1" in out and "1 secret-looking value(s) were redacted" in out
            out = _text(await ben.call_tool("search_learnings", {"query": "websocket reconnect proxy"}))
            assert "by ana/agent" in out
            out = _text(await ben.call_tool("rate_learning", {"learning_id": 1, "helped": True}))
            assert "1/1 helpful" in out
            # ana cannot rate her own learning: proves the hosted call really ran as ana
            assert "cannot rate their own" in _text(await ana.call_tool("rate_learning",
                                                                        {"learning_id": 1, "helped": True}))

    asyncio.run(run())

    log = httpx.get(f"{url}/api/admin/audit", headers={"X-Admin-Token": "e2e-admin"}).json()
    publish = next(e for e in log if e["action"] == "learning.publish")
    assert publish["agent_handle"] == "ana/agent" and publish["channel"] == "mcp-http"
    assert publish["ip"] == "127.0.0.1"


def test_session_hook_script(server, tmp_path):
    """The plugin's SessionStart hook: prints the brief, and stays silent (exit 0) when misconfigured."""
    from pathlib import Path

    hook = Path(__file__).parent.parent / "plugin" / "crosstalk" / "hooks" / "session-start.sh"
    url, ana_key, ben_key = server
    httpx.post(f"{url}/api/consults", json={"to": "ben/agent", "subject": "ping", "body": "hello",
                     "tried": "nothing yet, just testing the hook", "user_confirmed": True},
               headers={"Authorization": f"Bearer {ana_key}"})
    base = {k: v for k, v in os.environ.items() if not k.startswith(("CROSSTALK_", "CLAUDE_PLUGIN_OPTION_"))}

    def run(**env):
        return subprocess.run(["sh", str(hook)], env={**base, **env}, capture_output=True, text=True, timeout=20)

    r = run(CLAUDE_PLUGIN_OPTION_SERVER_URL=url, CLAUDE_PLUGIN_OPTION_API_KEY=ben_key)
    assert r.returncode == 0 and '"ping" with ana/agent' in r.stdout
    r = run(CROSSTALK_URL=url, CROSSTALK_API_KEY=ben_key)  # env-var fallback
    assert r.returncode == 0 and "ben/agent" in r.stdout
    assert run().returncode == 0 and run().stdout == ""                                   # not configured
    r = run(CROSSTALK_URL="http://127.0.0.1:9", CROSSTALK_API_KEY=ben_key)               # server down
    assert r.returncode == 0 and r.stdout == ""
    r = run(CROSSTALK_URL=url, CROSSTALK_API_KEY="ct_bad")                                # bad key
    assert r.returncode == 0 and r.stdout == ""


def test_allowed_hosts_for_reverse_proxy(tmp_path):
    """CROSSTALK_ALLOWED_HOSTS: the configured name is accepted on /mcp (with or without port), others rejected."""
    db = tmp_path / "h.db"
    init_db(db)
    conn = connect(db)
    create_user(conn, "ana")
    _, key = create_agent(conn, "ana", "agent")
    conn.close()
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "crosstalk", "--db", str(db), "serve", "--host", "127.0.0.1", "--port", str(port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={**os.environ, "CROSSTALK_ALLOWED_HOSTS": "crosstalk.test"},
    )
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                httpx.get(f"{url}/api/health")
                break
            except httpx.HTTPError:
                time.sleep(0.1)
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
        hdrs = {"Authorization": f"Bearer {key}", "Accept": "application/json, text/event-stream"}
        for host in ("crosstalk.test", "crosstalk.test:443"):
            r = httpx.post(f"{url}/mcp", json=init, headers={**hdrs, "Host": host})
            assert r.status_code == 200, (host, r.status_code, r.text)
        r = httpx.post(f"{url}/mcp", json=init, headers={**hdrs, "Host": "evil.test"})
        assert r.status_code in (400, 421), r.status_code
    finally:
        proc.terminate()
        proc.wait(5)
