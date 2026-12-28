"""Step MD2b acceptance: cross-file Markdown link integrity end to end.

Two levels:
- `collect_link_targets` inventory composition against a real git tree (the
  gitignored / untracked / symlink / gitlink distinctions the link rule trusts).
- the full `python -m tackbox.cli lint .` pipeline, proving a link to a
  gitignored file is a finding and - the cache-regression guard - that a warm
  cache never hides a target whose heading was renamed or which was deleted
  (mdlint is cacheable=False, so it always re-lints).
"""

from __future__ import annotations

import subprocess

from conftest import commit_all, git, init_repo, run_lint

from tackbox.gitfiles import collect_link_targets


# -- inventory composition (collect_link_targets over a real tree)


def test_inventory_excludes_gitignored_includes_untracked_not_ignored(tmp_path):
    init_repo(tmp_path)
    (tmp_path / "a.md").write_text("# a\n")
    (tmp_path / ".gitignore").write_text("ignored.md\n")
    (tmp_path / "ignored.md").write_text("# ignored\n")
    (tmp_path / "loose.md").write_text("# untracked but not ignored\n")
    commit_all(tmp_path)  # a.md + .gitignore committed; loose.md stays untracked

    inv = {path: kind for kind, path in collect_link_targets(tmp_path)}
    assert inv.get("a.md") == "F"
    assert inv.get("loose.md") == "F"  # untracked, not ignored -> a valid target
    assert "ignored.md" not in inv  # gitignored -> absent -> a link to it is broken


def test_inventory_marks_tracked_symlink_L_and_gitlink_G(tmp_path):
    init_repo(tmp_path)
    (tmp_path / "real.md").write_text("# real\n")
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"],
        cwd=tmp_path,
        input="real.md\n",
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()
    # Stage a symlink index entry without requiring Windows symlink privileges.
    git(tmp_path, "update-index", "--add", "--cacheinfo", f"120000,{blob},link.md")
    # A committed nested repo becomes a gitlink (mode 160000) in the parent index.
    sub = tmp_path / "vendor" / "sub"
    sub.mkdir(parents=True)
    init_repo(sub)
    (sub / "doc.md").write_text("# sub doc\n")
    commit_all(sub)
    git(tmp_path, "add", "real.md", "vendor/sub")
    git(tmp_path, "commit", "-q", "-m", "with symlink and gitlink")

    inv = {path: kind for kind, path in collect_link_targets(tmp_path)}
    assert inv.get("real.md") == "F"
    assert inv.get("link.md") == "L"
    assert inv.get("vendor/sub") == "G"


# -- full pipeline: gitignored target is a finding


def test_lint_flags_link_to_gitignored_target(tmp_path):
    init_repo(tmp_path)
    (tmp_path / "a.md").write_text("# a\n\n[x](secret.md)\n")
    (tmp_path / ".gitignore").write_text("secret.md\n")
    (tmp_path / "secret.md").write_text("# secret\n")
    commit_all(tmp_path)

    r = run_lint(tmp_path, tmp_path / "cache")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "MD-LINK" in r.stdout
    assert "secret.md" in r.stdout


# -- cache-regression: a warm cache never hides a broken target


def test_warm_cache_still_catches_renamed_target_heading(tmp_path):
    init_repo(tmp_path)
    (tmp_path / "a.md").write_text("# a\n\n[jump](b.md#target-heading)\n")
    (tmp_path / "b.md").write_text("# Target Heading\n")
    commit_all(tmp_path)
    cache_home = tmp_path / "cache"

    warm = run_lint(tmp_path, cache_home)
    assert warm.returncode == 0, warm.stdout + warm.stderr

    # a.md is untouched; only the target heading changes. A per-file mdlint cache
    # would call a.md clean and miss this - cacheable=False forces the re-lint.
    (tmp_path / "b.md").write_text("# Renamed Heading\n")
    commit_all(tmp_path, "rename heading")

    second = run_lint(tmp_path, cache_home)
    assert second.returncode == 1, second.stdout + second.stderr
    assert "fragment not found" in second.stdout


def test_warm_cache_still_catches_deleted_target(tmp_path):
    init_repo(tmp_path)
    (tmp_path / "a.md").write_text("# a\n\n[x](b.md)\n")
    (tmp_path / "b.md").write_text("# b\n")
    commit_all(tmp_path)
    cache_home = tmp_path / "cache"

    assert run_lint(tmp_path, cache_home).returncode == 0

    (tmp_path / "b.md").unlink()
    git(tmp_path, "rm", "-q", "b.md")
    commit_all(tmp_path, "drop target")

    second = run_lint(tmp_path, cache_home)
    assert second.returncode == 1, second.stdout + second.stderr
    assert "does not exist" in second.stdout


def test_a_scoped_warm_run_reads_a_changed_target_outside_the_scope(tmp_path):
    init_repo(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/a.md").write_text("# a\n\n[jump](../b.md#target-heading)\n")
    (tmp_path / "b.md").write_text("# Target Heading\n")
    commit_all(tmp_path)
    cache_home = tmp_path / "cache"
    warm = run_lint(tmp_path, cache_home, scope="docs")
    assert warm.returncode == 0, warm.stdout + warm.stderr
    (tmp_path / "b.md").write_text("# Other Heading!\n")
    second = run_lint(tmp_path, cache_home, scope="docs")
    assert second.returncode == 1 and "fragment not found" in second.stdout, second.stdout + second.stderr


def test_an_attribute_excluded_target_still_needs_the_anchor(tmp_path):
    init_repo(tmp_path)
    (tmp_path / ".gitattributes").write_text("gen.md linguist-generated\n")
    (tmp_path / "gen.md").write_text("# Real\n\n[broken](absent.md)\n")
    (tmp_path / "a.md").write_text("# a\n\n[ok](gen.md#real)\n\n[bad](gen.md#gone)\n")
    commit_all(tmp_path)
    result = run_lint(tmp_path, tmp_path / "cache")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "a.md:5" in result.stdout and "fragment not found" in result.stdout
    assert "a.md:3" not in result.stdout and "gen.md:" not in result.stdout


def test_markdown_facts_are_stored_only_when_caching(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    init_repo(root)
    (root / "a.md").write_text("# a\n")
    commit_all(root)
    cache_home = tmp_path / "cache"
    assert run_lint(root, cache_home, "--no-cache").returncode == 0
    assert not cache_home.exists()
    assert run_lint(root, cache_home).returncode == 0
    [own] = cache_home.glob("*/*/tackbox-mdlint")
    assert any(own.iterdir())
