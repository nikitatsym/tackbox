"""Fixtures for the root dev.py orchestrator (dev-script contract).

dev.py is a thin dispatcher over lint / test / e2e / check; these pin the
contract (e2e no-op, check = lint + test with both always run and failures
surfaced, usage exit code) without re-running the whole suite. The real
end-to-end proof is `python dev.py check` in acceptance.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager, redirect_stdout
from pathlib import Path

import pytest
from _upstream import serve, sha256
from conftest import commit_all, git, init_repo

ROOT = Path(__file__).resolve().parents[2]


def _load_dev():
    spec = importlib.util.spec_from_file_location("devscript", ROOT / "dev.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dev = _load_dev()


def test_e2e_is_noop():
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = dev.e2e()
    assert rc == 0
    assert "no e2e tests found" in buf.getvalue()


def test_check_runs_lint_then_test(monkeypatch):
    calls = []
    monkeypatch.setattr(dev, "lint", lambda: calls.append("lint") or 0)
    monkeypatch.setattr(dev, "test", lambda: calls.append("test") or 0)
    assert dev.check() == 0
    assert calls == ["lint", "test"]


def test_check_surfaces_lint_failure(monkeypatch):
    monkeypatch.setattr(dev, "lint", lambda: 1)
    monkeypatch.setattr(dev, "test", lambda: 0)
    assert dev.check() != 0


def test_check_runs_test_even_when_lint_fails(monkeypatch):
    # check aggregates: a lint failure must not skip the test suite, and the
    # aggregate exit is non-zero. Attacks the "check swallows a red lint" bug.
    calls = []
    monkeypatch.setattr(dev, "lint", lambda: calls.append("lint") or 1)
    monkeypatch.setattr(dev, "test", lambda: calls.append("test") or 0)
    assert dev.check() != 0
    assert calls == ["lint", "test"]


def _record_commands(monkeypatch, code=0):
    monkeypatch.setattr(dev, "_bootstrapped", False)
    monkeypatch.setattr(dev, "_python_runners", lambda: [])
    monkeypatch.setattr(dev, "_maven_runners", lambda: [])
    monkeypatch.setattr(dev, "_cargo_runners", lambda: [])
    monkeypatch.setattr(dev, "_provision_opengrep", lambda: 0)
    ran = []
    monkeypatch.setattr(dev, "_run", lambda cmd, env=None: ran.append(cmd) or code)
    return ran


def test_check_bootstraps_once_before_the_first_lint_command(monkeypatch):
    ran = _record_commands(monkeypatch)

    assert dev.check() == 0
    npm_ci = ["npm", "ci", "--no-audit", "--no-fund"]
    assert ran[0] == npm_ci
    assert ran.count(npm_ci) == 1
    assert ran[1] == ["go", "build", "./go/..."]


def test_lint_starts_with_npm_ci(monkeypatch):
    ran = _record_commands(monkeypatch)

    assert dev.lint() == 0
    assert ran[0] == ["npm", "ci", "--no-audit", "--no-fund"]


def test_test_starts_with_npm_ci(monkeypatch):
    ran = _record_commands(monkeypatch)

    assert dev.test() == 0
    assert ran[0] == ["npm", "ci", "--no-audit", "--no-fund"]


def test_failing_npm_ci_aborts_lint(monkeypatch):
    ran = _record_commands(monkeypatch, code=1)

    assert dev.lint() == 1
    assert ran == [["npm", "ci", "--no-audit", "--no-fund"]]


def test_run_pins_the_repo_root_as_cwd(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(dev.subprocess, "run", fake_run)
    assert dev._run(["tool", "arg"]) == 0
    assert calls == [(["tool", "arg"], {"cwd": dev._ROOT, "env": None})]


def test_fixture_failures_do_not_reach_the_callers_project(monkeypatch):
    names = {"TACKBOX_DSN", "SENTRY_DSN", "GLITCHTIP_DSN"}
    for name in names:
        monkeypatch.setenv(name, "https://key@example.invalid/1")
    assert not names & dev._fixture_env().keys()


def test_fixture_git_leaves_the_hook_repository_untouched(tmp_path, monkeypatch):
    real = tmp_path / "real"
    subprocess.run(["git", "init", "-q", str(real)], check=True)
    config = (real / ".git" / "config").read_text()
    monkeypatch.setenv("GIT_DIR", str(real / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(real / ".git" / "index"))
    suite = tmp_path / "suite"
    suite.mkdir()
    script = (
        "import subprocess, sys\n"
        "subprocess.run(['git', 'init', '-q'], cwd=sys.argv[1], check=True)\n"
        "open(sys.argv[1] + '/f.txt', 'w').close()\n"
        "subprocess.run(['git', 'add', 'f.txt'], cwd=sys.argv[1], check=True)\n"
    )
    assert dev._run([sys.executable, "-c", script, str(suite)], dev._fixture_env()) == 0
    assert (real / ".git" / "config").read_text() == config
    assert not (real / ".git" / "index").exists()
    assert (suite / ".git" / "index").is_file()


def test_lint_children_scan_the_hook_candidate_index(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "py").mkdir(parents=True)
    init_repo(repo)
    (repo / ".gitignore").write_text("notes.md\n")
    (repo / "a.md").write_text("# a\n")
    commit_all(repo)
    (repo / "notes.md").write_text("# notes\n\n[x](missing.md)\n")
    candidate = {**os.environ, "GIT_INDEX_FILE": str(tmp_path / "candidate-index")}
    subprocess.run(["git", "read-tree", "HEAD"], cwd=repo, env=candidate, check=True)
    subprocess.run(["git", "add", "-f", "notes.md"], cwd=repo, env=candidate, check=True)
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", candidate["GIT_INDEX_FILE"])
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "py"))
    monkeypatch.setenv("TACKBOX_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(dev, "_ROOT", repo)
    lint_from_py = [
        sys.executable, "-c",
        "import subprocess, sys\n"
        "lint = [sys.executable, '-m', 'tackbox.cli', 'lint', '.']\n"
        "sys.exit(subprocess.run(lint, cwd='py').returncode)\n",
    ]
    candidate_code = dev._run(lint_from_py, dev._checkout_env())
    isolated_code = dev._run(lint_from_py, dev._fixture_env())
    assert (candidate_code, isolated_code) == (1, 0)


def _capture_stdout(call):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = call()
    return code, buf.getvalue()


def _unexpected_run(cmd, env=None):
    pytest.fail(f"unexpected command: {cmd}")


_FIXTURE_ENV = {"FIXTURE": "1"}


def _opengrep_script(version: str) -> tuple[str, bytes]:
    if os.name == "nt":
        return "opengrep.cmd", f"@echo {version}\r\n".encode()
    return "opengrep", f"#!/bin/sh\necho {version}\n".encode()


@pytest.fixture
def served_opengrep(tmp_path, monkeypatch):
    """An isolated store for dev.py; `with provide(printed) as (upstream, name)`
    serves and pins an opengrep that prints `printed` as its version."""
    monkeypatch.setenv("TACKBOX_STORE", str(tmp_path / "store"))
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    monkeypatch.setattr(dev, "_opengrep_dir", None)
    monkeypatch.setattr(dev, "_bootstrap", lambda: 0)

    @contextmanager
    def provide(printed: str, wrong_sha: bool = False):
        name, body = _opengrep_script(printed)
        with serve({name: body}) as upstream:
            pin = {"version": "9.8.7", "source_url": upstream.url(name), "bin_name": name,
                   "archive_sha256": sha256(b"other" if wrong_sha else body)}
            monkeypatch.setattr(dev, "_opengrep_pin", lambda: pin)
            yield upstream, name

    return provide


def test_lint_and_standalone_test_run_the_pinned_opengrep_first_on_path(served_opengrep, monkeypatch):
    seen = []
    monkeypatch.setattr(dev, "_python_runners", lambda: [])
    monkeypatch.setattr(dev, "_maven_runners", lambda: [])
    monkeypatch.setattr(dev, "_cargo_runners", lambda: [])
    monkeypatch.setattr(dev, "_run", lambda cmd, env=None: seen.append((env or os.environ)["PATH"]) or 0)
    with served_opengrep("9.8.7") as (upstream, name):
        assert dev.test() == 0
        assert dev.lint() == 0
    assert upstream.hits == {name: 1}
    first = {path.split(os.pathsep)[0] for path in seen}
    assert first == {str(dev._opengrep_dir)}
    assert (dev._opengrep_dir / name).read_bytes() == upstream.files[name]
    assert shutil.which("opengrep", path=seen[0]) is not None


def test_an_opengrep_printing_another_version_stops_the_gate(served_opengrep, monkeypatch):
    monkeypatch.setattr(dev, "_run", _unexpected_run)
    with served_opengrep("1.0.0"):
        rc, output = _capture_stdout(dev.lint)
    assert rc == 2
    assert "--version exited 0: 1.0.0; pinned 9.8.7" in output


def test_an_opengrep_fetch_failure_names_the_artifact(served_opengrep, monkeypatch):
    monkeypatch.setattr(dev, "_run", _unexpected_run)
    with served_opengrep("9.8.7", wrong_sha=True), pytest.raises(SystemExit) as stop:
        dev.test()
    assert str(stop.value).startswith("dev.py: opengrep 9.8.7 from http://")
    assert "is not the pinned file" in str(stop.value)


def test_opengrep_pin_is_read_from_the_manifest(tmp_path, monkeypatch):
    pin = {
        "version": "9.8.7",
        "source_url": "https://example.invalid/9.8.7",
        "archive_sha256": "0" * 64,
        "bin_name": "opengrep",
    }
    entries = {
        key: {"wheel_plat": "any", "tools": {"opengrep": pin}}
        for key in (
            "linux-x86_64",
            "linux-aarch64",
            "macos-aarch64",
            "windows-x86_64",
        )
    }
    manifest = tmp_path / "engines" / "manifest.json"
    manifest.parent.mkdir()
    manifest.write_text(json.dumps({"platforms": entries}))
    monkeypatch.setattr(dev, "_ROOT", tmp_path)

    assert dev._opengrep_pin() == pin


def test_unknown_command_exits_2():
    r = subprocess.run(
        [sys.executable, str(ROOT / "dev.py"), "bogus"], capture_output=True, text=True
    )
    assert r.returncode == 2
    assert "usage" in r.stderr


def test_no_command_exits_2():
    r = subprocess.run(
        [sys.executable, str(ROOT / "dev.py")], capture_output=True, text=True
    )
    assert r.returncode == 2


# --- artifact-based test discovery (closes the silent-coverage-hole) ----------
#
# dev.py used to hand-list runners, so py/tackbox_report (34 tests) and
# java/report were never run by `check`. These pin the auto-discovery contract:
# every pyproject-with-tests and every root pom is found, with no allow/deny list.

_POM_NS = '<?xml version="1.0" encoding="UTF-8"?>\n<project xmlns="http://maven.apache.org/POM/4.0.0">\n'


def _write(path: Path, content: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def _pom(artifact: str, modules: list[str] | None = None) -> str:
    mods = ""
    if modules:
        inner = "".join(f"    <module>{m}</module>\n" for m in modules)
        mods = f"  <modules>\n{inner}  </modules>\n"
    return (
        f"{_POM_NS}  <modelVersion>4.0.0</modelVersion>\n"
        f"  <groupId>x</groupId><artifactId>{artifact}</artifactId><version>1</version>\n"
        f"{mods}</project>\n"
    )


def _rel(paths, root):
    return {Path(p).relative_to(root).as_posix() for p in paths}


def test_pyproject_with_tests_yields_a_runner(tmp_path):
    _write(tmp_path / "proj" / "pyproject.toml")
    (tmp_path / "proj" / "tests").mkdir(parents=True)
    assert dev._python_test_dirs(tmp_path) == [tmp_path / "proj"]
    (cmd,) = dev._python_runners(tmp_path)
    assert cmd == ["uv", "run", "--directory", str(tmp_path / "proj"),
                   "--group", "dev", "pytest", "-q"]


def test_pyproject_without_tests_is_skipped_and_announced(tmp_path):
    _write(tmp_path / "lib" / "pyproject.toml")  # no tests/ dir
    buf = io.StringIO()
    with redirect_stdout(buf):
        dirs = dev._python_test_dirs(tmp_path)
    assert dirs == []  # skipped...
    assert "dev.py: no tests/ in lib, skipped" in buf.getvalue()  # ...but never silently


def test_maven_module_child_is_not_run_standalone(tmp_path):
    _write(tmp_path / "pom.xml", _pom("parent", modules=["child"]))
    _write(tmp_path / "child" / "pom.xml", _pom("child"))
    assert _rel(dev._maven_root_poms(tmp_path), tmp_path) == {"pom.xml"}


def test_poms_under_pruned_dirs_are_ignored(tmp_path):
    _write(tmp_path / "target" / "pom.xml", _pom("in-target"))
    _write(tmp_path / "node_modules" / "dep" / "pom.xml", _pom("in-nm"))
    _write(tmp_path / "build" / "pkg" / "pyproject.toml")
    (tmp_path / "build" / "pkg" / "tests").mkdir(parents=True)
    _write(tmp_path / ".worktrees" / "branch" / "py" / "pyproject.toml")
    (tmp_path / ".worktrees" / "branch" / "py" / "tests").mkdir(parents=True)
    _write(tmp_path / ".worktrees" / "branch" / "java" / "pom.xml", _pom("in-worktree"))
    _write(tmp_path / "target" / "package" / "Cargo.toml")
    assert dev._maven_root_poms(tmp_path) == []
    assert dev._cargo_runners(tmp_path) == []
    assert dev._python_test_dirs(tmp_path) == []


def test_repo_shaped_tree_discovers_both_python_and_both_maven_suites(tmp_path):
    # ADVERSARIAL / regression for the incident: a tree shaped like the real repo
    # must surface BOTH python suites (py + the nested py/tackbox_report) and BOTH
    # standalone poms (java + java/report). The old hand-list ran only one of each.
    for d in ("py", "py/tackbox_report"):
        _write(tmp_path / d / "pyproject.toml")
        (tmp_path / d / "tests").mkdir(parents=True)
    _write(tmp_path / "java" / "pom.xml", _pom("javalint"))            # no <modules>
    _write(tmp_path / "java" / "report" / "pom.xml", _pom("report"))  # standalone
    assert _rel(dev._python_test_dirs(tmp_path), tmp_path) == {"py", "py/tackbox_report"}
    assert _rel(dev._maven_root_poms(tmp_path), tmp_path) == {
        "java/pom.xml", "java/report/pom.xml"
    }


def test_real_repo_discovery_contract():
    # Pins the live contract: adding a suite later is picked up with no dev.py
    # edit. If this changes, discovery (not a hard-coded list) changed.
    root = dev._ROOT
    assert _rel(dev._python_test_dirs(root), root) == {"py", "py/tackbox_report"}
    assert _rel(dev._maven_root_poms(root), root) == {"java/pom.xml", "java/report/pom.xml"}
    assert dev._cargo_runners(root) == [
        ["cargo", "test", "--locked", "--manifest-path", str(root / "markdown" / "Cargo.toml")]]




def test_test_fails_closed_without_gcc_on_windows(monkeypatch):
    monkeypatch.setattr(dev, "_bootstrap", lambda: 0)
    monkeypatch.setattr(dev, "_provision_opengrep", lambda: 0)
    monkeypatch.setattr(dev.sys, "platform", "win32")
    monkeypatch.setattr(dev.shutil, "which", lambda name: None)
    monkeypatch.setattr(dev, "_run", _unexpected_run)

    rc, output = _capture_stdout(dev.test)

    assert rc == 2
    assert "install gcc" in output
    assert "go test -race" in output


def test_test_runs_every_discovered_runner_even_after_a_failure(monkeypatch):
    monkeypatch.setattr(dev, "_python_runners", lambda *a, **k: [["PY1"], ["PY2"]])
    monkeypatch.setattr(dev, "_maven_runners", lambda *a, **k: [["MV1"], ["MV2"]])
    monkeypatch.setattr(dev, "_cargo_runners", lambda *a, **k: [["CG1"]])
    ran = []
    monkeypatch.setattr(dev, "_bootstrap", lambda: 0)
    monkeypatch.setattr(dev, "_provision_opengrep", lambda: 0)
    monkeypatch.setattr(dev, "_fixture_env", lambda: _FIXTURE_ENV)

    def fake_run(cmd, env=None):
        ran.append((cmd, env))
        return 1 if cmd == ["PY1"] else 0  # a mid-list failure

    monkeypatch.setattr(dev, "_run", fake_run)
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = dev.test()
    assert ran == [
        (cmd, _FIXTURE_ENV)
        for cmd in (dev._go_test_argv(), ["npm", "test"], ["PY1"], ["PY2"], ["MV1"], ["MV2"], ["CG1"])
    ]
    assert rc != 0  # the PY1 failure surfaces
    assert "dev.py: npm test" in buf.getvalue()  # each runner announced before it runs


# --- dev.py hook and the tracked .githooks/pre-commit ---------------------------


def _recording_hook(root: Path, label: str, log: Path) -> None:
    hook = root / ".githooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(f'#!/bin/sh\necho {label} >> "{log.as_posix()}"\n', newline="\n")
    hook.chmod(0o755)


def _hooks_path(repo: Path) -> str:
    return subprocess.run(["git", "config", "--local", "--get", "core.hooksPath"], cwd=repo,
                          capture_output=True, text=True).stdout.strip()


def _commit(root: Path) -> subprocess.CompletedProcess:
    (root / f"change-{len(list(root.iterdir()))}.txt").write_text("x\n")
    git(root, "add", ".")
    return subprocess.run(["git", "commit", "-q", "-m", "change"], cwd=root, capture_output=True, text=True)


def test_hook_sets_one_relative_path_and_each_worktree_runs_its_own_hook(tmp_path, monkeypatch):
    log = tmp_path / "hooks.log"
    main = tmp_path / "main"
    main.mkdir()
    init_repo(main)
    _recording_hook(main, "main", log)
    commit_all(main)
    linked = tmp_path / "linked"
    git(main, "worktree", "add", "-q", "-b", "feature", str(linked))
    _recording_hook(linked, "linked", log)
    commit_all(linked)
    monkeypatch.setattr(dev, "_ROOT", linked)

    rc, output = _capture_stdout(dev.hook)
    assert (rc, output) == (0, "dev.py: core.hooksPath set to .githooks\n")
    rc, output = _capture_stdout(dev.hook)
    assert (rc, output) == (0, "dev.py: core.hooksPath is already .githooks\n")
    assert _hooks_path(main) == ".githooks"

    assert _commit(linked).returncode == 0
    assert _commit(main).returncode == 0
    assert log.read_text().split() == ["linked", "main"]


def test_hook_refuses_another_hooks_path(tmp_path, monkeypatch, capsys):
    init_repo(tmp_path)
    git(tmp_path, "config", "core.hooksPath", ".husky")
    monkeypatch.setattr(dev, "_ROOT", tmp_path)
    assert dev.hook() == 2
    assert "core.hooksPath is already .husky" in capsys.readouterr().err
    assert _hooks_path(tmp_path) == ".husky"


def test_hook_refuses_to_shadow_installed_hooks(tmp_path, monkeypatch, capsys):
    init_repo(tmp_path)
    (tmp_path / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\n")
    monkeypatch.setattr(dev, "_ROOT", tmp_path)
    assert dev.hook() == 2
    assert "would replace: pre-commit" in capsys.readouterr().err
    assert _hooks_path(tmp_path) == ""


@pytest.mark.parametrize("gate_code", [0, 1])
def test_the_tracked_hook_gates_the_commit_through_a_python_that_runs(tmp_path, gate_code):
    repo = tmp_path / "repo"
    repo.mkdir()
    init_repo(repo)
    shutil.copytree(ROOT / ".githooks", repo / ".githooks")
    ran = tmp_path / "gate.log"
    (repo / "dev.py").write_text(
        "import sys\n"
        f"open({str(ran)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"sys.exit({gate_code})\n"
    )
    git(repo, "config", "core.hooksPath", ".githooks")
    # A python3 that exists but cannot run, like the Windows Store alias.
    broken = tmp_path / "broken"
    broken.mkdir()
    stub = broken / "python3"
    stub.write_text("#!/bin/sh\nexit 9009\n", newline="\n")
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{broken}{os.pathsep}{os.environ['PATH']}"}
    (repo / "a.txt").write_text("a\n")
    git(repo, "add", ".")
    result = subprocess.run(["git", "commit", "-q", "-m", "a"], cwd=repo, env=env, capture_output=True, text=True)
    assert ran.read_text() == "check\n"
    assert (result.returncode == 0) == (gate_code == 0), result.stderr
