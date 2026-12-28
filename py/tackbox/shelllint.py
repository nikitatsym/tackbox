from __future__ import annotations

import json
from pathlib import Path

from . import proc, sources


class ShellLintError(RuntimeError):
    """erclint could not run or answer for a shell file."""


def lint_argv(erclint: Path, repo_root: Path, files: list[str], paths_dir: Path) -> list[str]:
    listing = paths_dir / "shell-paths.txt"
    # erclint fails on a file that stopped being a shell script since dispatch.
    rows = [f"{sources.file_language(repo_root, file)}\t{file}\n" for file in files]
    listing.write_text("".join(rows), encoding="utf-8", newline="")
    return [str(erclint), "-shell-lint", "--paths-from", str(listing)]


def outline(erclint: Path, raw: bytes, dialect: str) -> sources.Outline | None:
    """The comments and functions of a UTF-8 text, or None when it does not parse."""
    argv = [str(erclint), "-shell-outline", dialect]
    command = " ".join(argv)
    try:
        result = proc.run_bytes(argv, input=raw, capture_output=True)
    except (OSError, proc.ChildStreamError) as error:
        raise ShellLintError(f"cannot run {command}: {error}") from error
    if result.returncode != 0:
        raise ShellLintError(f"{command} exited {result.returncode}: {proc.decode(result.stderr).strip()}")
    try:
        reply = json.loads(result.stdout)
        if reply is None:
            return None
        return sources.Outline(
            scopes=tuple(sources.Scope(**function) for function in reply["functions"]),
            comments=tuple(sources.Comment(**comment) for comment in reply["comments"]),
        )
    except (ValueError, TypeError, KeyError) as error:
        raise ShellLintError(f"{command} wrote no outline: {error!r}") from error
