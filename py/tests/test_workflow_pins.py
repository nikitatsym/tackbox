"""Supply-chain pins (finding B5): every workflow action is SHA-pinned.

A mutable action tag (`@v7`, `@release/v1`) lets an upstream tag move under
the release runners, including the `id-token: write` publish job. That is
remote policy for every `@latest` consumer, so it's asserted here rather than
only in a live run.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO / ".github" / "workflows"

# `uses:` value up to first whitespace (a trailing `# vX.Y.Z` comment is
# dropped by \S+). Matches both step-level and job-level `uses:`.
_USES_RE = re.compile(r"^\s*(?:-\s*)?uses:\s*(\S+)", re.MULTILINE)
_PINNED_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")


def _workflow_files() -> list[Path]:
    files = sorted(WORKFLOWS_DIR.glob("*.yml")) + sorted(WORKFLOWS_DIR.glob("*.yaml"))
    assert files, f"no workflow files under {WORKFLOWS_DIR.relative_to(REPO)}"
    return files


def _uses_refs(text: str) -> list[str]:
    return _USES_RE.findall(text)


def test_every_action_use_is_sha_pinned():
    """No workflow may reference an action by a mutable tag or branch. Local
    `./` reusable-workflow refs are not SHA-pinnable and are exempt."""
    total = 0
    for wf in _workflow_files():
        for ref in _uses_refs(wf.read_text()):
            if ref.startswith("./"):
                continue
            total += 1
            assert _PINNED_RE.match(ref), (
                f"{wf.name}: `uses: {ref}` is not pinned to a 40-hex commit SHA "
                f"(bare @vN / @branch tags are mutable)"
            )
    # Guard against the regex silently matching nothing (e.g. dir moved).
    assert total >= 30, f"expected many pinned action uses, found {total}"


def test_no_bare_tag_or_branch_refs_remain():
    """Adversarial mirror: explicitly reject the exact mutable forms the fix
    replaced, so a reintroduced `@v7` / `@release/v1` fails even if the SHA
    regex above is ever loosened."""
    bad = re.compile(r"@(?:v\d[\w.\-]*|release/\S+|main|master|latest)(?:\s|$)")
    for wf in _workflow_files():
        for line in wf.read_text().splitlines():
            m = _USES_RE.match(line)
            if not m or m.group(1).startswith("./"):
                continue
            assert not bad.search(line), (
                f"{wf.name}: mutable action ref in `{line.strip()}`"
            )


