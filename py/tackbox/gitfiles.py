"""Source set from git: the impure adapter over the pure source_set logic.

source_set.py stays subprocess-free (unit-testable without a repo); the
`git ls-files` shell-out that both the linter and doctor need lives here, plus
the sanitized `git check-attr` attribute-resolution seam (step 1's deliverable
to step 2) and the snapshot that rides on it.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable
from functools import cached_property
from pathlib import Path

from . import proc
from .source_set import (
    EXCLUSION_ATTRIBUTES,
    Snapshot,
    build_link_targets,
    build_snapshot,
    filter_source_set,
    parse_check_attr,
    parse_ls_files_stage,
    parse_ls_files_untracked,
)


class GitNames:
    """Git can retain the original spelling after a case-only rename."""

    def __init__(self, root: Path, names: Iterable[str]):
        self._root = os.path.normpath(root)
        self._names = frozenset(names)

    def of(self, path: str) -> str:
        """Return Git's spelling or leave an unknown path unchanged."""
        if path in self._names:
            return path
        full = os.path.normpath(os.path.join(self._root, path))
        name = full.removeprefix(self._root + os.sep).replace(os.sep, "/")
        if name in self._names:
            return name
        for variant in self._variants.get(full.casefold(), ()):
            known = os.path.join(self._root, variant)
            # On a case-sensitive filesystem these can be two files.
            if os.path.exists(full) and os.path.exists(known) and os.path.samefile(full, known):
                return variant
        return path

    @cached_property
    def _variants(self) -> dict[str, list[str]]:
        variants: dict[str, list[str]] = {}
        # jscpd names files by their resolved paths.
        for root in {self._root, os.path.realpath(self._root)}:
            for name in sorted(self._names):
                variants.setdefault(os.path.normpath(f"{root}/{name}").casefold(), []).append(name)
        return variants


class GitError(RuntimeError):
    """Git failed to start or returned an unexpected status."""


class AttributeResolutionError(GitError):
    """git check-attr failed or emitted malformed output."""


def git(cwd: Path, *args: str, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    """Capture raw bytes and raise GitError for exit codes outside `ok`."""
    try:
        completed = proc.run_bytes(["git", *args], cwd=cwd, capture_output=True)
    except (OSError, proc.ChildStreamError) as e:
        raise GitError(f"cannot run git {args[0]}: {e}") from e
    if completed.returncode not in ok:
        raise _failure(args[0], completed.returncode, proc.decode(completed.stderr))
    return completed


def _failure(command: str, code: int, stderr: str) -> GitError:
    return GitError(f"git {command} failed (exit {code}): {stderr.strip() or 'no diagnostic'}")


def find_worktree(cwd: str | None = None) -> Path | None:
    """Return None outside a repository, but raise GitError for a broken one."""
    try:
        completed = proc.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd, capture_output=True, env=os.environ | {"LC_ALL": "C", "LANG": "C"},
        )
    except (OSError, proc.ChildStreamError) as e:
        raise GitError(f"cannot run git rev-parse: {e}") from e
    if completed.returncode == 0:
        return Path(completed.stdout.strip())
    # A broken gitdir also reads "not a git repository", followed by its path.
    if any(line.startswith("fatal: not a git repository (or any ") for line in completed.stderr.splitlines()):
        return None
    raise _failure("rev-parse", completed.returncode, completed.stderr)


def _ls_files_raw(repo_root: Path) -> tuple[bytes, bytes]:
    return (git(repo_root, "ls-files", "-s", "-z").stdout,
            git(repo_root, "ls-files", "--others", "--exclude-standard", "-z").stdout)


def collect_source_set(repo_root: Path, scope: str = ".", changed_scope=None):
    """Return (files, warnings) before attribute exclusions; see collect_snapshot."""
    stage_raw, untracked_raw = _ls_files_raw(repo_root)
    return filter_source_set(
        parse_ls_files_stage(stage_raw),
        parse_ls_files_untracked(untracked_raw),
        scope,
        exists=lambda p: (repo_root / p).exists(),
        is_symlink=lambda p: (repo_root / p).is_symlink(),
        changed_scope=changed_scope,
    )


def collect_link_targets(repo_root: Path) -> list[tuple[str, str]]:
    """Markdown links can target files outside the lint scope, including excluded files."""
    stage_raw, untracked_raw = _ls_files_raw(repo_root)
    return build_link_targets(
        parse_ls_files_stage(stage_raw),
        parse_ls_files_untracked(untracked_raw),
        exists=lambda p: (repo_root / p).exists(),
        is_symlink=lambda p: (repo_root / p).is_symlink(),
    )


def resolve_attributes(
    repo_root: Path, paths: list[str], source: str | None = None
) -> dict[str, list[str]]:
    """The attribute-resolution seam (step 1 -> step 2): resolve the three honored
    exclusion attributes for explicitly given repo-relative paths, returning
    {path: [set attribute names]} for paths with at least one set. Existence on
    disk is not required - attributes match by path, so a would-be Write target
    under an excluded glob resolves excluded. `source` maps to `--source=<rev>`
    (the rev's attributes rather than the worktree's).

    Sanitized invocation, not provenance detection: GIT_ATTR_NOSYSTEM=1,
    core.attributesFile neutralized to os.devnull, GIT_ATTR_SOURCE dropped from
    the environment (a trailing `-c attr.tree=` cannot override it), and a
    trailing `-c attr.tree=` neutralizing any preconfigured attr.tree (verified
    on git 2.50.1: it would otherwise redirect reading to the committed tree,
    making an approved worktree edit silently inert). An explicit `source` still
    wins over the neutralizer. A subprocess failure or malformed output is loud
    (AttributeResolutionError)."""
    if not paths:
        return {}
    env = dict(os.environ)
    env["GIT_ATTR_NOSYSTEM"] = "1"
    env.pop("GIT_ATTR_SOURCE", None)
    argv = [
        "git",
        "-c",
        f"core.attributesFile={os.devnull}",
        "-c",
        "attr.tree=",
        "check-attr",
        "-z",
        "--stdin",
    ]
    if source is not None:
        argv.append(f"--source={source}")
    argv += list(EXCLUSION_ATTRIBUTES)
    stdin = "".join(p + "\0" for p in paths).encode("utf-8")
    completed = proc.run_bytes(
        argv, cwd=repo_root, input=stdin, capture_output=True, env=env
    )
    if completed.returncode != 0:
        detail = proc.decode(completed.stderr).strip()
        raise AttributeResolutionError(
            f"git check-attr failed (exit {completed.returncode}): {detail}"
        )
    try:
        return parse_check_attr(completed.stdout)
    except ValueError as e:
        raise AttributeResolutionError(f"malformed git check-attr output: {e}") from e


def collect_snapshot(
    repo_root: Path, scope: str = ".", changed_scope=None
) -> Snapshot:
    """One tree inventory `(included, excluded_pairs, warnings)` from one
    attribute resolution. The candidate source set is resolved once; excluded
    files leave `included` and land in `excluded_pairs`. Callers wanting a scoped
    view build this once whole-tree and narrow in Python (source_set.narrow_files)
    so no command resolves the same population twice."""
    files, warnings = collect_source_set(repo_root, scope, changed_scope)
    excluded_map = resolve_attributes(repo_root, files)
    return build_snapshot(files, excluded_map, warnings)
