"""One review, end to end: fetch the diff, ask the model, check its answer, post it."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .config import Settings
from .diff import DiffBundle, build_bundle
from .github import GitHubClient, GitHubError
from .llm import Comment, Reviewer

log = logging.getLogger(__name__)

LABELS = {
    "bug": "🐛 Bug",
    "security": "🔒 Security",
    "performance": "⚡ Performance",
    "error-handling": "🧯 Error handling",
    "maintainability": "🧹 Maintainability",
    "nit": "💬 Nit",
}
MAX_DESCRIPTION_CHARS = 4000


@dataclass
class Outcome:
    repo: str
    number: int
    head_sha: str
    posted: bool = False
    incremental: bool = False
    files_reviewed: int = 0
    comments: list[dict] = field(default_factory=list)
    dropped: int = 0
    body: str = ""
    note: str = ""


def build_prompt(pr: dict, bundle: DiffBundle, incremental: bool) -> str:
    description = (pr.get("body") or "").strip() or "(no description)"
    if len(description) > MAX_DESCRIPTION_CHARS:
        description = description[:MAX_DESCRIPTION_CHARS] + "\n...(truncated)"
    scope = (
        "This diff contains only the commits pushed since the last review."
        if incremental
        else "This diff is the whole pull request."
    )
    skipped = "\n".join(f"- {p} ({why})" for p, why in bundle.skipped) or "(none)"
    return (
        f"<pull_request>\nTitle: {pr.get('title', '')}\n"
        f"Branches: {pr['head']['ref']} -> {pr['base']['ref']}\n"
        f"Description:\n{description}\n</pull_request>\n\n"
        f"{scope}\nFiles not shown:\n{skipped}\n\n"
        f"<diff>\n{bundle.render()}\n</diff>"
    )


def validate_comments(comments: list[Comment], bundle: DiffBundle, settings: Settings) -> tuple[list[Comment], int]:
    """Keep only comments GitHub will accept, without duplicates, within the cap."""
    files = bundle.by_path()
    kept: list[Comment] = []
    seen: set[tuple[str, int]] = set()
    for c in comments:
        f = files.get(c.path)
        if f is None or c.line not in f.commentable or not c.body:
            continue
        if c.severity == "nit" and not settings.include_nits:
            continue
        if (c.path, c.line) in seen:
            continue
        seen.add((c.path, c.line))
        kept.append(c)
    kept = kept[: settings.max_comments]
    return kept, len(comments) - len(kept)


def format_comment(c: Comment) -> str:
    return f"**{LABELS.get(c.severity, c.severity)}**\n\n{c.body}"


def format_body(summary: str, n_comments: int, bundle: DiffBundle, settings: Settings, incremental: bool) -> str:
    scope = "new commits" if incremental else "full diff"
    footer = f"{n_comments} comment{'s' if n_comments != 1 else ''} · {len(bundle.files)} files reviewed ({scope}) · {settings.model}"
    if bundle.skipped:
        footer += f" · {len(bundle.skipped)} skipped"
    if n_comments == 0:
        summary += "\n\nNo issues found that need changes."
    return f"### Gemini review\n\n{summary}\n\n<sub>{footer}. Automated review: verify before acting.</sub>"


async def review_pull(
    gh: GitHubClient,
    reviewer: Reviewer,
    settings: Settings,
    repo: str,
    number: int,
    *,
    since_sha: str | None = None,
    dry_run: bool = False,
) -> Outcome:
    pr = await gh.get_pull(repo, number)
    head_sha = pr["head"]["sha"]
    outcome = Outcome(repo=repo, number=number, head_sha=head_sha)

    raw_files = None
    if since_sha and since_sha != head_sha:
        try:
            cmp = await gh.compare(repo, since_sha, head_sha)
            if cmp.get("status") == "ahead" and cmp.get("files"):
                raw_files, outcome.incremental = cmp["files"], True
        except GitHubError as e:  # force-pushes make the old head unreachable
            log.info("compare %s...%s failed (%s); reviewing the whole PR", since_sha[:7], head_sha[:7], e)
    if raw_files is None:
        raw_files = await gh.list_pull_files(repo, number)

    bundle = build_bundle(raw_files, settings.ignore, settings.max_diff_chars)
    outcome.files_reviewed = len(bundle.files)
    if not bundle.files:
        outcome.note = "nothing reviewable in the diff"
        return outcome

    result = await reviewer.review(build_prompt(pr, bundle, outcome.incremental))
    comments, outcome.dropped = validate_comments(result.comments, bundle, settings)
    outcome.comments = [
        {"path": c.path, "line": c.line, "side": "RIGHT", "body": format_comment(c)} for c in comments
    ]
    outcome.body = format_body(result.summary, len(comments), bundle, settings, outcome.incremental)
    if dry_run:
        return outcome

    try:
        await gh.create_review(repo, number, head_sha, outcome.body, outcome.comments)
    except GitHubError as e:
        if e.status != 422 or not outcome.comments:
            raise
        # GitHub rejected a line position (rare, e.g. the PR moved on meanwhile).
        # Post the same findings in the review body instead of losing them.
        log.warning("inline comments rejected (%s); posting them in the review body", e)
        listed = "\n\n".join(f"**`{c['path']}` line {c['line']}**: {c['body']}" for c in outcome.comments)
        outcome.body += f"\n\n---\n\n{listed}"
        outcome.comments = []
        await gh.create_review(repo, number, head_sha, outcome.body, [])
    outcome.posted = True
    return outcome
