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
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from tackbox import engines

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
