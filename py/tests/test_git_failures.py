from __future__ import annotations

import subprocess
import sys

import pytest
from conftest import commit_all, git, init_repo, tackbox_env

MARKED = "def f():\n    return 1  # no-report: the caller retries\n"


def _tackbox(root, *args):
    return subprocess.run([sys.executable, "-m", "tackbox.cli", *args], cwd=root, env=tackbox_env(),
                          capture_output=True, text=True)


def _outside(_root):
    return "not inside a git worktree"


def _broken_gitdir(root):
    (root / ".git").write_text("gitdir: ../gone\n")
    return "git rev-parse failed (exit 128): fatal: not a git repository: "


def _corrupt_index(root):
    init_repo(root, commit=True)
    (root / ".git/index").write_bytes(b"garbage" * 10)
    return "index file corrupt"


@pytest.mark.parametrize("damage", [_outside, _broken_gitdir, _corrupt_index])
@pytest.mark.parametrize(("command", "code"), [(["lint", "."], 2), (["approvals"], 1), (["escapes"], 1)])
def test_a_git_failure_is_one_reason_and_the_documented_code(tmp_path, damage, command, code):
    (tmp_path / "a.py").write_text("x = 1\n")
    reason = damage(tmp_path)
    result = _tackbox(tmp_path, *command)
    assert result.returncode == code, result.stdout + result.stderr
    assert result.stderr.startswith("tackbox: ") and reason in result.stderr
    assert "Traceback" not in result.stderr


def test_a_baseline_file_git_cannot_read_is_not_an_absent_one(tmp_path):
    (tmp_path / "a.py").write_text(MARKED)
    init_repo(tmp_path, commit=True)
    blob = subprocess.run(["git", "rev-parse", "HEAD:a.py"], cwd=tmp_path, capture_output=True, text=True).stdout.strip()
    stored = tmp_path / ".git/objects" / blob[:2] / blob[2:]
    stored.chmod(0o600)
    stored.unlink()
    result = _tackbox(tmp_path, "escapes", "--since", "HEAD")
    assert (result.returncode, result.stdout) == (1, "")
    assert "git show failed (exit 128): fatal: bad object HEAD:a.py" in result.stderr


def test_a_submodule_named_like_a_source_file_has_no_baseline_content(tmp_path):
    (tmp_path / "a.py").write_text(MARKED)
    init_repo(tmp_path, commit=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True).stdout.strip()
    git(tmp_path, "update-index", "--add", "--cacheinfo", f"160000,{head},three.js")
    git(tmp_path, "commit", "-q", "-m", "submodule")
    (tmp_path / "b.py").write_text("x = 1\n")
    commit_all(tmp_path)
    result = _tackbox(tmp_path, "escapes", "--since", "HEAD~1")
    assert result.returncode == 0, result.stderr
