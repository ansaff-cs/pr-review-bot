"""GitHub webhook receiver.

GitHub expects an answer within 10 seconds and a review takes longer, so the
handler checks the signature, decides whether to review, answers 202, and runs
the review in the background. Deploy with CPU always allocated
(``--no-cpu-throttling``) so Cloud Run keeps running it after the response.

Triggers:
* ``pull_request`` opened / reopened / ready_for_review: review the whole PR.
* ``pull_request`` synchronize (new commits): review only the new commits.
* ``issue_comment`` starting with ``/review`` on a PR, from an owner, member or
  collaborator: review the whole PR again.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
from collections import OrderedDict
from typing import Any, Callable

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .config import Settings
from .github import GitHubApp, GitHubClient
from .llm import GeminiReviewer, Reviewer
from .review import review_pull

log = logging.getLogger(__name__)

PR_ACTIONS = {"opened", "reopened", "ready_for_review", "synchronize"}
TRUSTED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
MAX_CONCURRENT_REVIEWS = 4


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[7:])


class _Seen:
    """Small LRU set: GitHub redelivers webhooks, and we must not review twice."""

    def __init__(self, size: int = 2000) -> None:
        self.size = size
        self._items: OrderedDict[str, None] = OrderedDict()

    def add(self, key: str) -> bool:
        """Add key; return False if it was already there."""
        if key in self._items:
            return False
        self._items[key] = None
        if len(self._items) > self.size:
            self._items.popitem(last=False)
        return True


def decide(event: str, payload: dict[str, Any], settings: Settings) -> dict[str, Any] | None:
    """Return review parameters for this event, or None to ignore it (with a reason in 'skip')."""
    repo = payload.get("repository", {}).get("full_name")
    installation = payload.get("installation", {}).get("id")
    if event == "pull_request":
        action = payload.get("action")
        pr = payload.get("pull_request", {})
        if action not in PR_ACTIONS:
            return {"skip": f"action {action}"}
        if pr.get("state") != "open":
            return {"skip": "PR not open"}
        if pr.get("draft") and not settings.review_drafts:
            return {"skip": "draft PR"}
        if settings.skip_bot_prs and pr.get("user", {}).get("type") == "Bot":
            return {"skip": "PR opened by a bot"}
        return {
            "repo": repo,
            "number": pr["number"],
            "installation": installation,
            "head_sha": pr["head"]["sha"],
            "since_sha": payload.get("before") if action == "synchronize" else None,
            "force": False,
        }
    if event == "issue_comment":
        comment = payload.get("comment", {})
        issue = payload.get("issue", {})
        if payload.get("action") != "created" or "pull_request" not in issue:
            return {"skip": "not a new PR comment"}
        if not comment.get("body", "").strip().lower().startswith("/review"):
            return {"skip": "not a /review command"}
        if comment.get("author_association") not in TRUSTED_ASSOCIATIONS:
            return {"skip": "commenter may not trigger reviews"}
        return {
            "repo": repo,
            "number": issue["number"],
            "installation": installation,
            "head_sha": None,
            "since_sha": None,
            "force": True,
            "comment_id": comment.get("id"),
        }
    return {"skip": f"event {event}"}


def create_app(
    settings: Settings | None = None,
    *,
    reviewer: Reviewer | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    github_factory: Callable[[httpx.AsyncClient, int], GitHubClient] | None = None,
) -> Starlette:
    settings = settings or Settings.from_env()
    deliveries = _Seen()
    reviewed_heads = _Seen()
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_REVIEWS)
    state: dict[str, Any] = {}

    def github_for(installation: int) -> GitHubClient:
        if github_factory:
            return github_factory(state["http"], installation)
        return GitHubClient(state["http"], state["app"].token_getter(installation))

    async def run_review(job: dict[str, Any]) -> None:
        async with semaphore:
            gh = github_for(job["installation"])
            try:
                if job.get("comment_id"):
                    try:
                        await gh.add_reaction(job["repo"], job["comment_id"], "eyes")
                    except Exception:  # a missing reaction is not worth failing over
                        pass
                outcome = await review_pull(
                    gh, state["reviewer"], settings, job["repo"], job["number"], since_sha=job["since_sha"]
                )
                log.info(
                    json.dumps(
                        {
                            "message": f"reviewed {job['repo']}#{job['number']}",
                            "repo": job["repo"],
                            "pr": job["number"],
                            "head_sha": outcome.head_sha,
                            "posted": outcome.posted,
                            "incremental": outcome.incremental,
                            "files": outcome.files_reviewed,
                            "comments": len(outcome.comments),
                            "dropped_comments": outcome.dropped,
                            "note": outcome.note or None,
                        }
                    )
                )
            except Exception:
                log.exception("review of %s#%s failed", job["repo"], job["number"])

    async def webhook(request: Request) -> Response:
        body = await request.body()
        if not verify_signature(settings.webhook_secret, body, request.headers.get("x-hub-signature-256")):
            return JSONResponse({"error": "invalid signature"}, status_code=401)
        event = request.headers.get("x-github-event", "")
        if event == "ping":
            return JSONResponse({"ok": True, "pong": True})
        delivery = request.headers.get("x-github-delivery", "")
        if delivery and not deliveries.add(delivery):
            return JSONResponse({"ok": True, "skipped": "duplicate delivery"})

        try:
            payload = json.loads(body)
        except ValueError:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        job = decide(event, payload, settings)
        if job is None or "skip" in job:
            return JSONResponse({"ok": True, "skipped": (job or {}).get("skip", "ignored")})
        if not job.get("installation"):
            return JSONResponse({"error": "no installation in payload"}, status_code=400)
        if job["head_sha"] and not job["force"]:
            if not reviewed_heads.add(f"{job['repo']}#{job['number']}@{job['head_sha']}"):
                return JSONResponse({"ok": True, "skipped": "commit already reviewed"})

        return JSONResponse(
            {"ok": True, "queued": f"{job['repo']}#{job['number']}"},
            status_code=202,
            background=BackgroundTask(run_review, job),
        )

    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def index(_: Request) -> Response:
        return JSONResponse({"service": "pr-review-bot", "webhook": "/webhook"})

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):
        missing = [n for n, v in [("GITHUB_WEBHOOK_SECRET", settings.webhook_secret)] if not v]
        if github_factory is None:
            missing += [n for n, v in [("GITHUB_APP_ID", settings.app_id), ("GITHUB_PRIVATE_KEY", settings.private_key)] if not v]
        if missing:
            raise RuntimeError(f"missing configuration: {', '.join(missing)}")
        async with httpx.AsyncClient(transport=transport) as http:
            state["http"] = http
            state["app"] = GitHubApp(settings.app_id, settings.private_key, http) if settings.app_id else None
            state["reviewer"] = reviewer or GeminiReviewer(settings.model, settings.max_comments, settings.include_nits)
            log.info("pr-review-bot ready (model %s)", settings.model)
            yield

    return Starlette(
        routes=[
            Route("/webhook", webhook, methods=["POST"]),
            Route("/healthz", health),
            Route("/", index),
        ],
        lifespan=lifespan,
    )
