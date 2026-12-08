"""Review any pull request from your terminal, without installing the GitHub App.

    uv run python scripts/review_pr.py owner/repo#123            # print the review
    uv run python scripts/review_pr.py owner/repo#123 --post     # also post it

Needs GITHUB_TOKEN (a token that can read the repo; --post also needs write
access to pull requests) and Gemini credentials: GOOGLE_API_KEY, or
GOOGLE_GENAI_USE_ENTERPRISE=1 + GOOGLE_CLOUD_PROJECT + GOOGLE_CLOUD_LOCATION
with `gcloud auth application-default login`.
"""

import argparse
import os
import re
import sys

import anyio
import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from reviewer.config import Settings  # noqa: E402
from reviewer.github import GitHubClient, static_token  # noqa: E402
from reviewer.llm import GeminiReviewer  # noqa: E402
from reviewer.review import review_pull  # noqa: E402


async def main(repo: str, number: int, post: bool) -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles
    token = os.environ.get("GITHUB_TOKEN") or sys.exit("set GITHUB_TOKEN")
    settings = Settings.from_env()
    reviewer = GeminiReviewer(settings.model, settings.max_comments, settings.include_nits)
    async with httpx.AsyncClient() as http:
        gh = GitHubClient(http, static_token(token))
        outcome = await review_pull(gh, reviewer, settings, repo, number, dry_run=not post)
    if outcome.note:
        print(outcome.note)
        return
    print(outcome.body)
    for c in outcome.comments:
        print(f"\n--- {c['path']}:{c['line']}\n{c['body']}")
    print(f"\n{'Posted' if outcome.posted else 'Not posted (dry run)'}; {outcome.dropped} comment(s) dropped as off-diff or over the cap.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pr", help="owner/repo#number")
    parser.add_argument("--post", action="store_true", help="post the review to GitHub")
    args = parser.parse_args()
    m = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)", args.pr)
    if not m:
        sys.exit("PR must look like owner/repo#123")
    anyio.run(main, m.group(1), int(m.group(2)), args.post)
