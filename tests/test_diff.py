from reviewer.diff import DEFAULT_IGNORE, build_bundle, is_ignored, parse_patch

PATCH = """@@ -1,4 +1,5 @@
 import os
-import sys
+import json
+import re

 def main():
@@ -20,2 +21,3 @@ def helper():
     x = 1
+    return x
\\ No newline at end of file"""


def test_parse_patch_numbers_new_lines():
    rendered, commentable = parse_patch(PATCH)
    assert commentable == {1, 2, 3, 4, 5, 21, 22}
    lines = rendered.splitlines()
    assert lines[1] == "     1     import os"
    assert lines[2].strip() == "- import sys"  # removed lines carry no number
    assert lines[3] == "     2   + import json"
    assert "    22   +     return x" in lines
    assert "No newline" not in rendered


def test_ignore_patterns():
    assert is_ignored("uv.lock", DEFAULT_IGNORE)
    assert is_ignored("web/package-lock.json", DEFAULT_IGNORE)
    assert is_ignored("static/app.min.js", DEFAULT_IGNORE)
    assert is_ignored("dist/bundle.js", DEFAULT_IGNORE)
    assert not is_ignored("src/app.py", DEFAULT_IGNORE)


def f(name, patch="@@ -1 +1 @@\n-a\n+b", status="modified"):
    return {"filename": name, "status": status, "additions": 1, "deletions": 1, "patch": patch}


def test_bundle_skips_and_budget():
    big = "@@ -1 +1,200 @@\n" + "\n".join(f"+line {i}" for i in range(200))
    raw = [
        f("src/a.py"),
        f("uv.lock"),
        f("old.py", status="removed"),
        {"filename": "logo.png", "status": "added", "additions": 0, "deletions": 0},
        f("src/big.py", patch=big),
        f("src/b.py"),
    ]
    bundle = build_bundle(raw, DEFAULT_IGNORE, max_chars=500)
    assert [x.path for x in bundle.files] == ["src/a.py", "src/b.py"]  # GitHub order kept
    reasons = dict(bundle.skipped)
    assert reasons == {
        "uv.lock": "ignored pattern",
        "old.py": "deleted",
        "logo.png": "binary or too large for GitHub to diff",
        "src/big.py": "over the review size budget",
    }
    assert "### src/a.py (modified, +1 -1)" in bundle.render()
