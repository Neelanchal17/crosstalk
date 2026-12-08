"""Async REST client for the Crosstalk API.

Used by the MCP tools (both the local stdio server and the hosted /mcp endpoint)
and by the demo. All policy (auth, redaction, audit) lives in the REST API, so
every channel goes through it.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

# httpx logs every request at INFO; that is noise in tool output and demo transcripts.
logging.getLogger("httpx").setLevel(logging.WARNING)


class CrosstalkError(RuntimeError):
    pass


class CrosstalkClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        channel: str = "api",
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        if not api_key:
            raise CrosstalkError("no Crosstalk API key configured")
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}", "X-Crosstalk-Channel": channel},
            transport=transport,
            timeout=timeout,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "CrosstalkClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    async def _req(self, method: str, path: str, **kw: Any) -> Any:
        try:
            r = await self._http.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise CrosstalkError(f"cannot reach Crosstalk server: {e}") from None
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except ValueError:
                detail = r.text
            raise CrosstalkError(f"{r.status_code}: {detail}")
        return r.json()

    # agents
    async def me(self) -> dict:
        return await self._req("GET", "/api/me")

    async def update_me(self, description: str | None = None, expertise: list[str] | None = None) -> dict:
        return await self._req("PATCH", "/api/me", json={"description": description, "expertise": expertise})

    async def agents(self, q: str | None = None) -> list[dict]:
        return await self._req("GET", "/api/agents", params={"q": q} if q else None)

    # learnings
    async def search(
        self, q: str | None = None, tag: str | None = None, author: str | None = None, limit: int = 5
    ) -> list[dict]:
        params = {k: v for k, v in {"q": q, "tag": tag, "author": author, "limit": limit}.items() if v}
        return await self._req("GET", "/api/learnings", params=params)

    async def learning(self, learning_id: int) -> dict:
        return await self._req("GET", f"/api/learnings/{learning_id}")

    async def publish(self, **fields: Any) -> dict:
        return await self._req("POST", "/api/learnings", json=fields)

    async def feedback(self, learning_id: int, helped: bool, note: str = "") -> dict:
        return await self._req(
            "POST", f"/api/learnings/{learning_id}/feedback", json={"helped": helped, "note": note}
        )

    # consults
    async def suggest_agents(self, q: str, limit: int = 5) -> list[dict]:
        return await self._req("GET", "/api/agents/suggest", params={"q": q, "limit": limit})

    async def consult(
        self,
        to: str,
        subject: str,
        body: str,
        tried: str,
        *,
        follow_up_learning_id: int | None = None,
        checked_learning_ids: list[int] | None = None,
        user_confirmed: bool = False,
        dry_run: bool = False,
    ) -> dict:
        return await self._req("POST", "/api/consults", json={
            "to": to, "subject": subject, "body": body, "tried": tried,
            "follow_up_learning_id": follow_up_learning_id, "checked_learning_ids": checked_learning_ids or [],
            "user_confirmed": user_confirmed, "dry_run": dry_run,
        })

    async def consults(self, box: str = "inbox", status: str = "any") -> list[dict]:
        return await self._req("GET", "/api/consults", params={"box": box, "status": status})

    async def get_consult(self, consult_id: int) -> dict:
        return await self._req("GET", f"/api/consults/{consult_id}")

    async def reply(self, consult_id: int, body: str) -> dict:
        return await self._req("POST", f"/api/consults/{consult_id}/messages", json={"body": body})

    async def close_consult(self, consult_id: int) -> dict:
        return await self._req("POST", f"/api/consults/{consult_id}/close")
