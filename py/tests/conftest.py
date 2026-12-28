"""Session-wide env hygiene: cache/store redirects + host-git isolation.

Every subprocess started by a test inherits `os.environ`, so pointing
TACKBOX_CACHE_HOME and XDG_DATA_HOME at session tmp dirs here guarantees no
test can write into the developer's real `~/.cache/tackbox` or
`~/.local/share/tackbox`. The engine store is the exception when dev.py sets
TACKBOX_STORE: the suite then shares the verified store dev.py provisions
instead of refetching every engine per run. Individual tests that want tighter
isolation override the env vars themselves (see test_cli_cache.py,
test_store.py).

A git hook (pre-commit runs this suite) exports GIT_DIR/GIT_INDEX_FILE for
the host repo; inherited by nested git in tests, they redirect every git
call into the host repo instead of the test's tmp repo.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tackbox import cli, engines, store

# Repo `py/` dir - what tests put on a subprocess PYTHONPATH so a fresh
# interpreter imports the in-tree tackbox.
_PY_DIR = Path(__file__).resolve().parents[1]

# The suite's text I/O contract is UTF-8: fixtures are read by engines (node,
# go, java) as UTF-8 regardless of the console code page, and tackbox children
# emit UTF-8 (proc.py / cli reconfigure). Exporting PYTHONUTF8 makes every
# python child locale-independent; a direct pytest run on a cp1252 box still
# writes its OWN fixtures with the locale unless started via dev.py, which
# exports this before pytest starts.
os.environ.setdefault("PYTHONUTF8", "1")

_HOST_GIT_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
)


def _redirect(env_var: str, prefix: str) -> None:
    if os.environ.get(env_var):
        return
    tmp = tempfile.mkdtemp(prefix=prefix)
    os.environ[env_var] = tmp
    atexit.register(shutil.rmtree, tmp, ignore_errors=True)


def pytest_configure(config):
    for var in _HOST_GIT_ENV:
        os.environ.pop(var, None)
    _redirect("TACKBOX_CACHE_HOME", "tackbox-test-cache-")
    _redirect("XDG_DATA_HOME", "tackbox-test-xdg-")


@pytest.fixture(autouse=True)
def _fresh_tool_resolution(monkeypatch):
    """engines.tool() resolves once per process; each test resolves in its own env."""
    monkeypatch.setattr(engines, "_tools", {})


@pytest.fixture
def unavailable_jscpd(tmp_path_factory, monkeypatch) -> str:
    """Select a store whose jscpd entry lacks its install record, for this process
    and its children; return the start of the refusal it causes."""
    monkeypatch.setenv(store.STORE_ENV, str(tmp_path_factory.mktemp("store")))
    pin = engines.tool_pins()["jscpd"]
    entry = store.entry_dir("jscpd", pin["version"], pin)
    entry.mkdir()
    return f"{entry} is incomplete: it has no install record"


@pytest.fixture
def unavailable_ast_grep(monkeypatch) -> str:
    """Make ast-grep unresolvable in this process; return the reason given."""
    reason = "ast-grep is not beside the Python interpreter"
    resolve = engines._resolve

    def without_ast_grep(name):
        if name == "ast-grep":
            raise engines.EnginesStoreError(reason)
        return resolve(name)

    monkeypatch.setattr(engines, "_resolve", without_ast_grep)
    return reason


@pytest.fixture
def events(monkeypatch):
    """Request bodies sent to the local TACKBOX_DSN receiver."""
    received: list[str] = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(self.rfile.read(int(self.headers["Content-Length"])).decode())
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("TACKBOX_DSN", f"http://key@127.0.0.1:{server.server_port}/1")
    monkeypatch.delenv(engines.USE_INSTALLED_ENV, raising=False)
    yield received
    server.shutdown()
    server.server_close()


# How the `broken` module of `go_modules` fails -> what its diagnosis must say.
GO_MODULE_FAILURES = {
    "start": "No such file or directory",
    "exit": "analyzer crashed",
    "exit after a streamed finding": "analyzer crashed",
    "package listing": "unknown directive",
    "package digest": "absent",
}


@dataclass
class GoModules:
    """A repo of the Go modules `broken` and `healthy`, under a fake erclint
    that finds an unchecked error on line 3 of each module in `dirty`."""

    root: Path
    dirty: tuple[str, ...] = ("healthy",)
    failure: str | None = None

    def fail(self, failure: str) -> None:
        self.failure = failure
        if failure == "package listing":
            (self.root / "broken/go.mod").write_text("garbage directive\n")
        if failure == "package digest":
            (self.root / "broken/p.go").write_text('package broken\n\nimport _ "broken/absent"\n')

    def lint(self, argv: list[str], module: str) -> subprocess.CompletedProcess:
        finding = {"posn": f"{self.root / module / 'p.go'}:3:1", "message": "unchecked error"}
        if module == "broken" and self.failure == "start":
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        if module == "broken" and self.failure == "exit":
            return subprocess.CompletedProcess(argv, 3, b"", b"analyzer crashed")
        if module == "broken" and self.failure == "exit after a streamed finding":
            streamed = {module: {"errcheck": [{**finding, "suppressed": True}]}}
            return subprocess.CompletedProcess(argv, 2, json.dumps(streamed).encode(), b"analyzer crashed")
        found = {module: {"errcheck": [finding]}} if module in self.dirty else {}
        return subprocess.CompletedProcess(argv, 0, json.dumps(found).encode(), b"")


@pytest.fixture
def go_modules(tmp_path, monkeypatch) -> GoModules:
    modules = GoModules(tmp_path / "repo")
    for module in ("broken", "healthy"):
        (modules.root / module).mkdir(parents=True)
        (modules.root / module / "go.mod").write_text(f"module {module}\n\ngo 1.24\n")
        (modules.root / module / "p.go").write_text(f"package {module}\n\nfunc Run() {{}}\n")
    (modules.root / "dev.py").write_text("")
    init_repo(modules.root, commit=True)
    spec = engines.EngineSpec("erclint", frozenset({".go"}), lambda *_: ["fixture-erclint"], package_mode=True)
    monkeypatch.setattr(cli, "active_engines", lambda: [spec])
    monkeypatch.setattr(cli, "_print_banner", lambda *_: None)
    monkeypatch.setenv("TACKBOX_CACHE_HOME", str(tmp_path / "cache"))
    real_run = engines.proc.run_bytes

    def run(argv, **kwargs):
        if argv[0] == "fixture-erclint":
            return modules.lint(argv, Path(kwargs["cwd"]).name)
        return real_run(argv, **kwargs)

    monkeypatch.setattr(engines.proc, "run_bytes", run)
    monkeypatch.chdir(modules.root)
    return modules


# -- shared scaffolding for CLI/hook tests (imported: `from conftest import ...`)


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def init_repo(root: Path, *, commit: bool = False) -> None:
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@t")
    git(root, "config", "user.name", "t")
    if commit:
        git(root, "add", ".")
        git(root, "commit", "-q", "-m", "fixture")


def break_gitdir(root: Path, git_file: str = "gitdir: ../gone\n") -> str:
    """Return the failure that Git itself gives for the broken `root/.git`."""
    (root / ".git").write_text(git_file)
    refused = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=root, capture_output=True, text=True,
                             env=os.environ | {"LC_ALL": "C", "LANG": "C"})
    reason = refused.stderr.strip()
    assert refused.returncode == 128 and reason, refused
    return f"git rev-parse failed (exit 128): {reason}"


def commit_all(root: Path, msg: str = "snap") -> None:
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", msg)


def tackbox_env(**overrides: str) -> dict[str, str]:
    """os.environ plus PYTHONPATH pointing at the in-tree tackbox, so a spawned
    `python -m tackbox.cli` runs this checkout. overrides win (e.g. cache home)."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_PY_DIR)
    env.update(overrides)
    return env


def plant(root: Path, code: str) -> str:
    """A PYTHONPATH under which every Python child runs `code` at startup."""
    root.mkdir()
    (root / "sitecustomize.py").write_text(code)
    return os.pathsep.join([str(root), str(_PY_DIR)])


def run_lint(repo, cache_home, *extra):
    """`python -m tackbox.cli lint . [extra]` under `repo` with the cache redirected
    to `cache_home`. Shared by the cache and mdlint-link CLI tests so the spawn
    boilerplate does not clone across files (jscpd)."""
    return subprocess.run(
        [sys.executable, "-m", "tackbox.cli", "lint", ".", *extra],
        cwd=repo,
        env=tackbox_env(TACKBOX_CACHE_HOME=str(cache_home)),
        capture_output=True,
        text=True,
    )


def lint_quality(tmp_path, capsys, no_cache: bool = True) -> tuple[int, str, str, list[tuple[str, str]]]:
    """Return exit code, stdout, stderr and CodeQuality (rule, path) pairs."""
    report = tmp_path / "quality.json"
    code = cli._run_lint(".", no_cache, False, None, codequality_path=str(report))
    console = capsys.readouterr()
    issues = [(issue["check_name"], issue["location"]["path"]) for issue in json.loads(report.read_text())]
    return code, console.out, console.err, issues


def check_event(events: list[str], wrapper: str, stage: str, reason: str, private: str) -> None:
    assert len(events) == 1, f"{len(events)} events for one defect"
    [body] = events
    event = json.loads(body.split("\n")[2])
    assert event["fingerprint"] == [wrapper, stage]
    assert reason in event["exception"][-1]["value"]
    assert not re.search(private, body), body


def count_calls(monkeypatch, module, name: str) -> dict:
    """Wrap `module.name` to count its invocations; returns a {'n': int} counter.
    Shared so the seam-spy blocks across the attribute tests do not clone each
    other (jscpd)."""
    counter = {"n": 0}
    real = getattr(module, name)

    def wrapper(*args, **kwargs):
        counter["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, wrapper)
    return counter
