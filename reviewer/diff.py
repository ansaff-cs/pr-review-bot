"""Unified-diff handling: number the lines for the model, and know where comments may go.

GitHub only accepts a review comment on a line that appears in the pull
request's diff. We render each file's patch with new-file line numbers so the
model can cite them, and record the set of lines that can carry a comment, so
anything the model invents outside the diff is dropped before posting.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")

# Files that are rarely worth an LLM's attention and often huge.
DEFAULT_IGNORE = [
    "*.lock",
    "*-lock.json",
    "*-lock.yaml",
    "go.sum",
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.svg",
    "*.snap",
    "dist/*",
    "build/*",
    "vendor/*",
    "node_modules/*",
    "*_pb2.py",
    "*.pb.go",
    "*.generated.*",
]


@dataclass
class FileDiff:
    path: str
    status: str  # added, modified, removed, renamed...
    additions: int
    deletions: int
    patch: str | None
    commentable: set[int] = field(default_factory=set)
    rendered: str = ""


def parse_patch(patch: str) -> tuple[str, set[int]]:
    """Return the patch with new-side line numbers, and the commentable lines."""
    out: list[str] = []
    commentable: set[int] = set()
    new_line = 0
    for raw in patch.splitlines():
        m = _HUNK_RE.match(raw)
        if m:
            new_line = int(m.group(3))
            out.append(raw)
            continue
        if raw.startswith("\\"):  # "\ No newline at end of file"
            continue
        tag, text = (raw[:1], raw[1:]) if raw else (" ", "")
        if tag == "-":
            out.append(f"{'':>6}   - {text}")
        elif tag in ("+", " "):
            commentable.add(new_line)
            out.append(f"{new_line:>6}   {tag} {text}")
            new_line += 1
    return "\n".join(out), commentable


def is_ignored(path: str, patterns: list[str]) -> bool:
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(path, p) or fnmatch.fnmatch(name, p) for p in patterns)


@dataclass
class DiffBundle:
    files: list[FileDiff]
    skipped: list[tuple[str, str]]  # (path, reason)

    def render(self) -> str:
        parts = []
        for f in self.files:
            parts.append(f"### {f.path} ({f.status}, +{f.additions} -{f.deletions})\n{f.rendered}")
        return "\n\n".join(parts)

    def by_path(self) -> dict[str, FileDiff]:
        return {f.path: f for f in self.files}


def build_bundle(raw_files: list[dict], ignore: list[str], max_chars: int) -> DiffBundle:
    """Turn GitHub's file list into what the model sees, within a size budget.

    Smaller files go first so one giant file can't crowd out the rest.
    """
    files: list[FileDiff] = []
    skipped: list[tuple[str, str]] = []
    candidates = []
    for f in raw_files:
        path = f["filename"]
        if f.get("status") == "removed":
            skipped.append((path, "deleted"))
        elif is_ignored(path, ignore):
            skipped.append((path, "ignored pattern"))
        elif not f.get("patch"):
            skipped.append((path, "binary or too large for GitHub to diff"))
        else:
            candidates.append(f)

    budget = max_chars
    for f in sorted(candidates, key=lambda f: len(f["patch"])):
        rendered, commentable = parse_patch(f["patch"])
        if len(rendered) > budget:
            skipped.append((f["filename"], "over the review size budget"))
            continue
        budget -= len(rendered)
        files.append(
            FileDiff(
                path=f["filename"],
                status=f.get("status", "modified"),
                additions=f.get("additions", 0),
                deletions=f.get("deletions", 0),
                patch=f["patch"],
                commentable=commentable,
                rendered=rendered,
            )
        )
    order = {f["filename"]: i for i, f in enumerate(raw_files)}
    files.sort(key=lambda fd: order[fd.path])  # back to GitHub's order for reading
    return DiffBundle(files=files, skipped=skipped)
