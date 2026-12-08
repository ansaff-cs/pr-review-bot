"""Minimal GitHub REST client, authenticated as a GitHub App installation or with a token."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any, Awaitable, Callable

import httpx
import jwt

API = "https://api.github.com"
_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}

TokenGetter = Callable[[], Awaitable[str]]


class GitHubApp:
    """Mints installation tokens from the App's private key, cached until near expiry."""

    def __init__(self, app_id: str, private_key: str, http: httpx.AsyncClient) -> None:
        self.app_id = app_id
        # Keys pasted into .env files often have literal "\n" instead of newlines.
        self.private_key = private_key.replace("\\n", "\n")
        self.http = http
        self._tokens: dict[int, tuple[str, float]] = {}
        self._lock = asyncio.Lock()

    def app_jwt(self) -> str:
        now = int(time.time())
        payload = {"iat": now - 60, "exp": now + 540, "iss": str(self.app_id)}
        return jwt.encode(payload, self.private_key, algorithm="RS256")

    async def installation_token(self, installation_id: int) -> str:
        async with self._lock:
            cached = self._tokens.get(installation_id)
            if cached and time.time() < cached[1]:
                return cached[0]
            resp = await self.http.post(
                f"{API}/app/installations/{installation_id}/access_tokens",
                headers={**_HEADERS, "Authorization": f"Bearer {self.app_jwt()}"},
            )
            resp.raise_for_status()
            data = resp.json()
            expires = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")).timestamp()
            self._tokens[installation_id] = (data["token"], expires - 300)
            return data["token"]

    def token_getter(self, installation_id: int) -> TokenGetter:
        return lambda: self.installation_token(installation_id)


def static_token(token: str) -> TokenGetter:
    async def get() -> str:
        return token

    return get


class GitHubError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status


class GitHubClient:
    def __init__(self, http: httpx.AsyncClient, token: TokenGetter) -> None:
        self.http = http
        self.token = token

    async def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        headers = {**_HEADERS, "Authorization": f"Bearer {await self.token()}"}
        resp = await self.http.request(method, f"{API}{path}", headers=headers, timeout=30, **kw)
        if resp.status_code >= 400:
            try:
                msg = resp.json().get("message", resp.text)
            except ValueError:
                msg = resp.text
            raise GitHubError(resp.status_code, msg)
        return resp

    async def get_pull(self, repo: str, number: int) -> dict:
        return (await self._request("GET", f"/repos/{repo}/pulls/{number}")).json()

    async def list_pull_files(self, repo: str, number: int, limit: int = 300) -> list[dict]:
        files: list[dict] = []
        page = 1
        while len(files) < limit:
            batch = (
                await self._request("GET", f"/repos/{repo}/pulls/{number}/files", params={"per_page": 100, "page": page})
            ).json()
            files.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return files[:limit]

    async def compare(self, repo: str, base: str, head: str) -> dict:
        return (await self._request("GET", f"/repos/{repo}/compare/{base}...{head}")).json()

    async def create_review(self, repo: str, number: int, commit_id: str, body: str, comments: list[dict]) -> dict:
        payload = {"commit_id": commit_id, "event": "COMMENT", "body": body, "comments": comments}
        return (await self._request("POST", f"/repos/{repo}/pulls/{number}/reviews", json=payload)).json()

    async def add_reaction(self, repo: str, comment_id: int, content: str = "eyes") -> None:
        await self._request("POST", f"/repos/{repo}/issues/comments/{comment_id}/reactions", json={"content": content})
