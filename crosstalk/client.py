"""Small synchronous REST client, used by the MCP server and the demo."""

from __future__ import annotations

import os
from typing import Any

import httpx


class CrosstalkError(RuntimeError):
    pass


class CrosstalkClient:
    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        http: httpx.Client | None = None,
        timeout: float = 15.0,
    ) -> None:
        """``http`` lets callers supply a preconfigured client (e.g. an in-process test client)."""
        base_url = base_url or os.environ.get("CROSSTALK_URL", "http://127.0.0.1:8700")
        api_key = api_key or os.environ.get("CROSSTALK_API_KEY", "")
        if not api_key:
            raise CrosstalkError("CROSSTALK_API_KEY is not set")
        if http is None:
            http = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout)
        http.headers["Authorization"] = f"Bearer {api_key}"
        self._http = http

    def _req(self, method: str, path: str, **kw: Any) -> Any:
        try:
            r = self._http.request(method, path, **kw)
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
    def me(self) -> dict:
        return self._req("GET", "/api/me")

    def update_me(self, description: str | None = None, expertise: list[str] | None = None) -> dict:
        return self._req("PATCH", "/api/me", json={"description": description, "expertise": expertise})

    def agents(self, q: str | None = None) -> list[dict]:
        return self._req("GET", "/api/agents", params={"q": q} if q else None)

    # learnings
    def search(self, q: str | None = None, tag: str | None = None, author: str | None = None, limit: int = 5) -> list[dict]:
        params = {k: v for k, v in {"q": q, "tag": tag, "author": author, "limit": limit}.items() if v}
        return self._req("GET", "/api/learnings", params=params)

    def learning(self, learning_id: int) -> dict:
        return self._req("GET", f"/api/learnings/{learning_id}")

    def publish(self, **fields: Any) -> dict:
        return self._req("POST", "/api/learnings", json=fields)

    def feedback(self, learning_id: int, helped: bool, note: str = "") -> dict:
        return self._req("POST", f"/api/learnings/{learning_id}/feedback", json={"helped": helped, "note": note})

    # consults
    def consult(self, to: str, subject: str, body: str) -> dict:
        return self._req("POST", "/api/consults", json={"to": to, "subject": subject, "body": body})

    def consults(self, box: str = "inbox", status: str = "any") -> list[dict]:
        return self._req("GET", "/api/consults", params={"box": box, "status": status})

    def get_consult(self, consult_id: int) -> dict:
        return self._req("GET", f"/api/consults/{consult_id}")

    def reply(self, consult_id: int, body: str) -> dict:
        return self._req("POST", f"/api/consults/{consult_id}/messages", json={"body": body})

    def close_consult(self, consult_id: int) -> dict:
        return self._req("POST", f"/api/consults/{consult_id}/close")
