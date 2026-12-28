import json
import subprocess
import sys

import pytest

from conftest import commit_all, git, init_repo, run_lint, tackbox_env
from test_cli_hook_protocol import _decide, _edit_target, _event
from tackbox import approvals, cli
from tackbox.approvals import FILENAME

REASON = "cleanup is best effort"
SWALLOW = f"  # no-report: {REASON}\n  rm x || true\n"
EMPTY_CATCH = "try { Get-Item x } catch { }\n"


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    init_repo(root)
    (root / "dev.py").write_text("")
    return root


def _new_markers(repo, rev):
    result = subprocess.run([sys.executable, "-m", "tackbox.cli", "escapes", "--since", rev], cwd=repo,
                            env=tackbox_env(), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return sorted((entry["file"], entry["line"]) for entry in json.loads(result.stdout)["entries"]
                  if entry["kind"] == "marker")


def test_escapes_classifies_the_baseline_by_its_git_bytes(repo):
    wide = f"# no-report: {REASON}\n{EMPTY_CATCH}"
    (repo / "deploy").write_text("#!/bin/bash\n" + SWALLOW)
    (repo / "notes").write_text(SWALLOW)
    (repo / "wide.ps1").write_text(wide, encoding="utf-16")
    commit_all(repo)
    assert _new_markers(repo, "HEAD") == []
    # The marker text in `notes` is old, but only now does an engine read it.
    (repo / "notes").write_text("#!/bin/sh\n" + SWALLOW)
    (repo / "wide.ps1").write_text(wide + "# no-report: another tolerated failure\n", encoding="utf-16")
    assert _new_markers(repo, "HEAD") == [("notes", 2), ("wide.ps1", 3)]


def test_a_marker_deleted_with_its_shebang_leaves_session_debt(repo):
    (repo / "deploy").write_text("#!/bin/bash\nclean() {\n" + SWALLOW + "}\n")
    (repo / ".tackbox").mkdir()
    (repo / FILENAME).write_text(f"deploy#clean: no-report: {REASON}\n")
    commit_all(repo)
    other = _event("pre", "edit", [_edit_target(repo, "other.py", ["x = 1"])])
    assert _decide(other)["decision"] == "allow"
    (repo / "deploy").write_text("#!/usr/bin/env python3\nprint(1)\n")
    decision = _decide(other)
    assert decision["decision"] == "block"
    assert f"{FILENAME}:1: approval has no matching marker" in decision["reason"]


OLD = "# no-report: old debt belongs to CI\n"
NEW = "# no-report: this session added it\n"
PWSH = "#!/usr/bin/env pwsh\n"
UTF16 = ("utf-16-le", "utf-16-be")
SCRIPTS = [("wide.ps1", ""), ("wide.PSM1", ""), ("deploy", PWSH)]


def _save(path, text, codec):
    """`utf-8` writes no byte-order mark, every other codec does."""
    path.write_bytes((text if codec == "utf-8" else "\ufeff" + text).encode(codec.removesuffix("-sig")))


def _approve(repo, *entries):
    (repo / ".tackbox").mkdir()
    (repo / FILENAME).write_text("".join(f"{entry}\n" for entry in entries))


def _debt(repo):
    """Lines of new unapproved markers by file, and manifest lines of new orphans."""
    gaps = []
    report = cli._hook_session_report(repo, gaps)
    assert gaps == [] and report.unresolvable == []
    return [(marker.file, marker.line) for marker in report.uncovered], [orphan.line for orphan in report.orphans]


@pytest.mark.parametrize("codec", UTF16)
@pytest.mark.parametrize("name, head", SCRIPTS)
def test_only_a_marker_added_to_utf16_is_session_debt(repo, name, head, codec):
    text = head + OLD + EMPTY_CATCH
    _save(repo / name, text, codec)
    commit_all(repo)
    _save(repo / name, text + "Write-Output 1\n", codec)
    assert _debt(repo) == ([], [])
    _save(repo / name, head + "Write-Output 1\n" + OLD + NEW + EMPTY_CATCH, codec)
    assert _debt(repo) == ([(name, 3 + bool(head))], [])


@pytest.mark.parametrize("codec", UTF16)
@pytest.mark.parametrize("name, head", SCRIPTS)
@pytest.mark.parametrize("delete_file", [False, True])
def test_a_marker_deleted_from_utf16_leaves_session_debt(repo, name, head, codec, delete_file):
    _save(repo / name, head + NEW + EMPTY_CATCH, codec)
    _approve(repo, f"{name}: {NEW[2:-1]}", "gone.ps1: no-report: an old orphan belongs to CI")
    commit_all(repo)
    assert _debt(repo) == ([], [])
    if delete_file:
        (repo / name).unlink()
    else:
        _save(repo / name, head + EMPTY_CATCH, codec)
    assert _debt(repo) == ([], [1])


def test_a_utf16_script_replaced_by_binary_leaves_session_debt(repo):
    _save(repo / "deploy", PWSH + NEW + EMPTY_CATCH, "utf-16-le")
    _approve(repo, f"deploy: {NEW[2:-1]}")
    commit_all(repo)
    (repo / "deploy").write_bytes(b"\x00\x01\x02")
    assert _debt(repo) == ([], [1])


@pytest.mark.parametrize("before, after", [
    ("utf-8", "utf-16-le"), ("utf-16-le", "utf-8"), ("utf-16-le", "utf-16-be"), ("utf-8", "utf-8-sig"),
])
def test_a_new_encoding_does_not_make_old_debt_new(repo, before, after):
    _save(repo / "wide.ps1", OLD + EMPTY_CATCH, before)
    commit_all(repo)
    _save(repo / "wide.ps1", (OLD + EMPTY_CATCH).replace("\n", "\r\n"), after)
    assert _debt(repo) == ([], [])
    _save(repo / "wide.ps1", OLD + EMPTY_CATCH + NEW, after)
    assert _debt(repo) == ([("wide.ps1", 3)], [])


def test_a_staged_new_utf16_file_is_all_session_debt(repo):
    commit_all(repo)
    _save(repo / "wide.ps1", NEW + EMPTY_CATCH, "utf-16-le")
    git(repo, "add", "wide.ps1")
    assert _debt(repo) == ([("wide.ps1", 1)], [])


@pytest.mark.parametrize("codec", ["utf-8", "utf-16-le"])
def test_a_new_shebang_does_not_make_old_lines_new(repo, codec):
    _save(repo / "deploy", OLD + EMPTY_CATCH, codec)
    commit_all(repo)
    _save(repo / "deploy", PWSH + OLD + EMPTY_CATCH, codec)
    assert _debt(repo) == ([], [])


def test_source_that_git_is_told_not_to_diff_still_has_session_debt(repo):
    (repo / ".git/info/attributes").write_text("*.py -diff\n")
    (repo / "a.py").write_text(OLD + "x = 1\n")
    commit_all(repo)
    (repo / "a.py").write_text(OLD + "x = 1\n" + NEW)
    assert _debt(repo) == ([("a.py", 3)], [])


def test_a_deleted_line_that_starts_with_dashes_leaves_session_debt(repo):
    (repo / "a.js").write_text("let i = 1\n--i // no-report: the counter is private\n")
    _approve(repo, "a.js: no-report: the counter is private")
    commit_all(repo)
    (repo / "a.js").write_text("let i = 1\n")
    assert _debt(repo) == ([], [1])


def test_session_debt_reads_no_unrelated_binary(repo, monkeypatch):
    for name in ("logo.png", "blob"):
        (repo / name).write_bytes(b"\x00\x01")
    _save(repo / "wide.ps1", EMPTY_CATCH, "utf-16-le")
    _save(repo / "same.ps1", OLD + EMPTY_CATCH, "utf-16-le")
    commit_all(repo)
    for name in ("logo.png", "blob"):
        (repo / name).write_bytes(b"\x00\x02")
    _save(repo / "wide.ps1", NEW + EMPTY_CATCH, "utf-16-le")
    shown = []

    def recorded(root, *args, **options):
        if args[0] == "show":
            shown.append(args[1])
        return run(root, *args, **options)

    run = approvals.git
    monkeypatch.setattr(approvals, "git", recorded)
    assert _debt(repo) == ([("wide.ps1", 1)], [])
    assert shown == ["HEAD:wide.ps1"]


def _post(repo, name, added):
    return _decide(_event("post", "edit", [_edit_target(repo, name, added)]))


def test_the_hook_reports_shell_findings_on_added_lines_only(repo):
    (repo / "deploy").write_text("#!/bin/bash\nold || true\nnew || true\nplain\n")
    commit_all(repo)
    assert _post(repo, "deploy", ["plain"]) == {"decision": "allow", "reason": ""}
    reason = _post(repo, "deploy", ["new || true"])["reason"]
    assert "deploy:3: SH002: " in reason and "deploy:2:" not in reason


def test_the_hook_reports_a_file_no_rule_could_read_whatever_the_edit(repo):
    (repo / "broken.sh").write_text("plain\nif run; then\n  rm x\n")
    (repo / "broken.ps1").write_text("Write-Output 1\nfunction {\n")
    commit_all(repo)
    assert ": SH001: " in _post(repo, "broken.sh", ["plain"])["reason"]
    assert ": PS000: " in _post(repo, "broken.ps1", ["Write-Output 1"])["reason"]


def test_the_hook_locates_added_text_in_utf16(repo):
    (repo / "wide.ps1").write_bytes(("\ufeffWrite-Output 1\r\n" + EMPTY_CATCH).encode("utf-16-le"))
    commit_all(repo)
    decision = _post(repo, "wide.ps1", [EMPTY_CATCH.strip()])
    assert decision["decision"] == "block" and "wide.ps1:2: PS001: " in decision["reason"], decision
    assert _post(repo, "wide.ps1", ["Write-Output 1"]) == {"decision": "allow", "reason": ""}


def test_an_unchecked_powershell_file_fails_the_gate_without_an_unused_marker(repo, tmp_path):
    (repo / "broken.ps1").write_text(f"# no-report: {REASON}\nfunction {{\n")
    (repo / "good.ps1").write_text("Write-Output 1\n")
    (repo / ".tackbox").mkdir()
    (repo / FILENAME).write_text(f"broken.ps1: no-report: {REASON}\n")
    commit_all(repo)
    report = tmp_path / "issues.json"
    for _run in ("cold", "warm"):
        result = run_lint(repo, tmp_path / "cache", "--codequality", str(report))
        assert result.returncode == 1, result.stdout + result.stderr
        assert "MARK001" not in result.stdout and "good.ps1" not in result.stdout
        assert "approval has no matching marker" not in result.stdout
        issues = {(issue["check_name"], issue["location"]["path"]) for issue in json.loads(report.read_text())}
        assert issues == {("PS000", "broken.ps1"), ("tackbox-approvals", "broken.ps1")}
