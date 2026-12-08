"""Settings from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from .diff import DEFAULT_IGNORE


def _bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    app_id: str = ""
    private_key: str = ""
    webhook_secret: str = ""
    model: str = "gemini-3.5-flash"
    max_comments: int = 10
    max_diff_chars: int = 150_000
    include_nits: bool = False
    skip_bot_prs: bool = True
    review_drafts: bool = False
    ignore: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE))

    @classmethod
    def from_env(cls) -> "Settings":
        extra = [p.strip() for p in os.environ.get("IGNORE_PATHS", "").split(",") if p.strip()]
        return cls(
            app_id=os.environ.get("GITHUB_APP_ID", "").strip(),
            private_key=os.environ.get("GITHUB_PRIVATE_KEY", "").strip(),
            webhook_secret=os.environ.get("GITHUB_WEBHOOK_SECRET", "").strip(),
            model=os.environ.get("REVIEW_MODEL", cls.model),
            max_comments=int(os.environ.get("MAX_COMMENTS", cls.max_comments)),
            max_diff_chars=int(os.environ.get("MAX_DIFF_CHARS", cls.max_diff_chars)),
            include_nits=_bool("REVIEW_NITS", False),
            skip_bot_prs=_bool("SKIP_BOT_PRS", True),
            review_drafts=_bool("REVIEW_DRAFTS", False),
            ignore=list(DEFAULT_IGNORE) + extra,
        )
