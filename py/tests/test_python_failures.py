from __future__ import annotations

import json

import pytest
from conftest import init_repo, plant, run_lint

from tackbox import cache, cli
from tackbox.engines import DEV_ENGINES, located_findings, run_engines, run_failed

PYRULES = next(engine for engine in DEV_ENGINES if engine.id == "pyrules")
SWALLOW = "def run():\n    try:\n        work()\n    except ValueError:\n        pass\n"
SWALLOWED = ("python-swallowed-exception", "swallow.py", 2)
BROKEN = "def fine():\n    return 1\n\n\ndef broken(:\n    pass\n"

both_modes = pytest.mark.parametrize("machine", [False, True])


def _check(root, files, machine, reporters=()):
    (root / "swallow.py").write_text(SWALLOW)
    [result] = run_engines([(PYRULES, files)], root, root, reporters, machine)
    return result, {(f.rule, f.file, f.line) for f in located_findings("pyrules", result.stdout, root)}


@both_modes
@pytest.mark.parametrize("files", [["swallow.py", "sub/broken.py"], ["sub/broken.py", "swallow.py"]])
def test_a_syntax_error_is_a_finding_beside_the_other_files(tmp_path, machine, files):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub/broken.py").write_text(BROKEN)
    result, findings = _check(tmp_path, files, machine)
    assert findings == {SWALLOWED, ("python-syntax-error", "sub/broken.py", 5)}
    assert (result.exit_code, result.stderr) == (1, "")
    assert result.checked == ({"swallow.py"} if machine else set())


@both_modes
@pytest.mark.parametrize("files", [["odd.py", "swallow.py"], ["swallow.py", "odd.py"]], ids=["first", "last"])
@pytest.mark.parametrize("source", [
    b"x = 1\ny = 2\nz = '\xff'\n",
    b"# coding: nope\nfoo = 1\n",
    b"# coding: hex\nfoo = 1\n",
    b"# coding: undefined\nfoo = 1\n",
], ids=["invalid bytes", "unknown codec", "binary codec", "undefined codec"])
def test_text_python_cannot_decode_is_a_syntax_error(tmp_path, machine, files, source):
    (tmp_path / "odd.py").write_bytes(source)
    result, findings = _check(tmp_path, files, machine)
    assert findings == {SWALLOWED, ("python-syntax-error", "odd.py", 1)}
    assert (result.exit_code, result.stderr) == (1, "")
    assert result.checked == ({"swallow.py"} if machine else set())


def _after_analysis_of_odd(root, statement):
    return plant(root / "site", f"""
import os
from tackbox.pyrules.checker import Plugin

init = Plugin.__init__

def planted(self, tree, filename, file_tokens):
    init(self, tree, filename, file_tokens)
    if filename == "odd.py":
        {statement}

Plugin.__init__ = planted
""")


def _check_between(root, name, machine):
    (root / "after.py").write_text(SWALLOW)
    result, findings = _check(root, ["swallow.py", name, "after.py"], machine)
    assert findings == {SWALLOWED, ("python-swallowed-exception", "after.py", 2)}
    assert result.checked == ({"swallow.py", "after.py"} if machine else set())
    assert run_failed("pyrules", result.runs()[0]) and result.exit_code == 2
    return result.stderr


@both_modes
@pytest.mark.parametrize(("source", "reason"), [
    (None, "FileNotFoundError: "),
    ("x = " + " + ".join(["1"] * 3000), "RecursionError: maximum recursion depth exceeded"),
    ("x = " + "-" * 20000 + "1", "MemoryError"),
    # Only the TBX rules run out of depth here; pyflakes takes fewer frames per attribute.
    ("x = a" + ".b" * 400, "RecursionError: maximum recursion depth exceeded"),
], ids=["absent", "long sum", "parser overflow", "long attribute chain"])
def test_a_file_that_cannot_be_checked_leaves_the_files_around_it(tmp_path, machine, source, reason):
    if source is not None:
        (tmp_path / "odd.py").write_text(source)
    stderr = _check_between(tmp_path, "odd.py", machine)
    assert stderr.startswith(f"pyrules: cannot check odd.py: {reason}") and "Traceback" not in stderr


@both_modes
def test_an_analyzer_defect_keeps_its_traceback_and_the_other_files(tmp_path, monkeypatch, machine):
    monkeypatch.setenv("PYTHONPATH", _after_analysis_of_odd(tmp_path, 'raise KeyError("planted defect")'))
    (tmp_path / "odd.py").write_text("x = 1\n")
    stderr = _check_between(tmp_path, "odd.py", machine)
    assert "pyrules: cannot check odd.py: " in stderr
    assert "in planted" in stderr and "KeyError: 'planted defect'" in stderr


@both_modes
def test_a_file_deleted_after_its_analysis_loses_no_finding(tmp_path, monkeypatch, machine):
    monkeypatch.setenv("PYTHONPATH", _after_analysis_of_odd(tmp_path, "os.unlink(filename)"))
    (tmp_path / "odd.py").write_text("import os as _os\n" + SWALLOW)
    result, findings = _check(tmp_path, ["odd.py", "swallow.py"], machine)
    assert not (tmp_path / "odd.py").exists()
    assert findings == {SWALLOWED, ("python-swallowed-exception", "odd.py", 3)}
    assert (result.exit_code, result.stderr) == (1, "")
    assert result.checked == ({"odd.py", "swallow.py"} if machine else set())


@both_modes
def test_a_reporter_file_that_does_not_parse_leaves_the_files_checked(tmp_path, machine):
    (tmp_path / "sink.py").write_text(BROKEN)
    result, findings = _check(tmp_path, ["swallow.py"], machine, (("sink.py", "fine", "capture"),))
    assert findings == {SWALLOWED} and result.exit_code == 2
    assert ".tackbox/reporters: cannot parse sink.py: " in result.stderr and "line 5" in result.stderr


def test_a_syntax_error_is_never_cached_as_clean(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "broken.py").write_text(BROKEN)
    (repo / "clean.py").write_text("def run():\n    return 1\n")
    init_repo(repo, commit=True)
    report = tmp_path / "quality.json"
    for _run in ("cold", "warm"):
        result = run_lint(repo, tmp_path / "cache", "--codequality", str(report))
        assert result.returncode == 1, result.stdout + result.stderr
        assert "broken.py:5:" in result.stdout and "python-syntax-error" in result.stdout
        [issue] = json.loads(report.read_text())
        assert (issue["check_name"], issue["location"]["path"], issue["location"]["lines"]["begin"]) == (
            "python-syntax-error", "broken.py", 5)


def test_a_file_the_cache_cannot_digest_leaves_the_others_checked(tmp_path, monkeypatch, capsys):
    for name in ("locked.py", "swallow.py"):
        (tmp_path / name).write_text(SWALLOW)
    init_repo(tmp_path, commit=True)
    digest = cache.sha256_file

    def locked(path):
        if path.name == "locked.py":
            raise PermissionError(13, "Permission denied", str(path))
        return digest(path)

    monkeypatch.setattr(cache, "sha256_file", locked)
    monkeypatch.setattr(cli, "active_engines", lambda: [PYRULES])
    monkeypatch.setattr(cli, "_print_banner", lambda *_: None)
    monkeypatch.setenv("TACKBOX_CACHE_HOME", str(tmp_path / ".git/cache"))
    monkeypatch.chdir(tmp_path)
    report = tmp_path / ".git/quality.json"
    assert cli._run_lint(".", False, False, None, str(report)) == 2
    console = capsys.readouterr()
    assert "swallow.py:2:" in console.out
    assert "Permission denied" in console.err
    assert {(i["check_name"], i["location"]["path"]) for i in json.loads(report.read_text())} == {
        ("python-swallowed-exception", "swallow.py"), ("tackbox-engine-error", "locked.py"),
    }
