import json
import subprocess
import sys

import pytest

from conftest import commit_all, init_repo, run_lint, tackbox_env
from tackbox import engines, shelllint, sources


@pytest.fixture(scope="module")
def erclint():
    return engines.erclint_exe()


def _write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())


def _lint(repo, *args):
    report = repo.parent / "issues.json"
    result = run_lint(repo, repo.parent / "cache", "--codequality", str(report), *args)
    issues = [(issue["location"]["path"], issue["location"]["lines"]["begin"], issue["check_name"])
              for issue in json.loads(report.read_text())]
    return result, sorted(issues)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    init_repo(root)
    return root


def test_dialect_follows_the_shebang_then_the_extension(repo):
    _write(repo, {
        "lib.sh": "list=(1 2)\nrun || true\n",
        "strict.sh": "#!/bin/sh\nrun\nlist=(1 2)\n",
        "hooks/pre-commit": "#!/bin/dash\n[[ -f x ]]\n",
        "deploy": "#!/usr/bin/env bash\n[[ -f x ]] || :\n",
        "tool": "#!/usr/bin/env python3\nrun || true\n",
        "notes": "run || true\n",
        "zsh.sh": "#!/bin/zsh\nrun || true\n",
    })
    result, issues = _lint(repo)
    assert issues == [
        ("deploy", 2, "SH002"), ("hooks/pre-commit", 2, "SH001"),
        ("lib.sh", 2, "SH002"), ("strict.sh", 3, "SH001"),
    ], (result.stdout, result.stderr)
    assert result.returncode == 1


def test_markers_need_approval_and_a_finding(repo):
    _write(repo, {
        "clean.sh": "clean() {\n  # no-report: cleanup is best effort\n  rm x || true\n}\n"
                    "# check-skip: the variable holds options\n# shellcheck disable=SC2086\nrun $x\n",
        "stale.sh": "# no-report: cleanup is best effort\nrm x\n",
    })
    result, issues = _lint(repo)
    assert result.returncode == 1 and "SH002" not in [rule for _, _, rule in issues], issues
    draft = subprocess.run([sys.executable, "-m", "tackbox.cli", "approvals", "--draft"], cwd=repo,
                           env=tackbox_env(), capture_output=True, text=True)
    approved = [
        "clean.sh#clean: no-report: cleanup is best effort",
        "clean.sh: check-skip: the variable holds options",
        "stale.sh: no-report: cleanup is best effort",
    ]
    assert sorted(line for line in draft.stdout.splitlines() if line.startswith(("clean", "stale"))) == approved
    _write(repo, {".tackbox/approvals": "\n".join(approved) + "\n"})
    for _ in range(2):  # the second run reads the cache
        result, issues = _lint(repo)
        assert issues == [("stale.sh", 1, "MARK001")], (result.stdout, result.stderr)


def test_an_unchecked_file_fails_with_the_parser_error_despite_a_marker(repo):
    _write(repo, {
        "broken.sh": "# no-report: cleanup is best effort\nif run; then\n  rm x || true\n",
        "good.sh": "run || true\n",
        ".tackbox/approvals": "broken.sh: no-report: cleanup is best effort\n"
                              "latin.sh: no-report: cleanup is best effort\n",
    })
    (repo / "latin.sh").write_bytes(b"# no-report: cleanup is best effort\n# \xcf\xf0\nrm x\n")
    for _ in range(2):  # an unchecked file is never cached as clean
        result, issues = _lint(repo)
        assert result.returncode == 1
        assert "broken.sh:2: SH001: File not checked: parser error: `if` statement must end with `fi`" in result.stdout
        assert "latin.sh:2: SH001: File not checked: parser error: invalid UTF-8 encoding" in result.stdout
        assert [issue for issue in issues if issue[2] != "tackbox-approvals"] == [
            ("broken.sh", 2, "SH001"), ("good.sh", 1, "SH002"), ("latin.sh", 2, "SH001")]


def test_a_new_shebang_changes_the_verdict_of_a_cached_file(repo):
    body = "[[ -f x ]]\n"
    _write(repo, {"check": "#!/bin/bash\n" + body})
    commit_all(repo)
    assert _lint(repo)[1] == []
    _write(repo, {"check": "#!/bin/sh\n" + body})
    assert _lint(repo)[1] == [("check", 2, "SH001")]


def test_outline_addresses_utf8_bytes(erclint):
    text = "f() {\n  : '\u043f' # one\n}\n"
    outline = shelllint.outline(erclint, text.encode(), sources.POSIX)
    assert outline == sources.Outline(
        scopes=(sources.Scope(0, len(text.encode()) - 1, "f"),),
        comments=(sources.Comment(text.encode().index(b"#"), 2, "# one"),),
    )
    assert shelllint.outline(erclint, b"x=(1)\n", sources.POSIX) is None


def test_outline_failures_are_not_a_syntax_verdict(erclint, tmp_path):
    with pytest.raises(shelllint.ShellLintError, match="cannot run"):
        shelllint.outline(tmp_path / "absent", b"", sources.BASH)
    with pytest.raises(shelllint.ShellLintError, match="unknown shell dialect"):
        shelllint.outline(erclint, b"", sources.POWERSHELL)


def test_a_file_that_is_no_longer_shell_fails_the_run(erclint, tmp_path):
    _write(tmp_path, {"gone": "#!/usr/bin/env python3\n", "kept.sh": "run || true\n"})
    argv = shelllint.lint_argv(erclint, tmp_path, ["gone", "kept.sh"], tmp_path)
    result = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 2 and "gone: unknown shell dialect" in result.stderr
    assert result.stdout.startswith("kept.sh:1: SH002: ")
