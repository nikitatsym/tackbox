#!/usr/bin/env python3
"""tackbox dev script: lint / test / e2e / check / hook (dev-script spec).

One entry point for the same checks locally and in CI. `check` = lint +
test and is what the pre-commit hook (`hook` installs it) and CI run. Host
toolchains are assumed present; repo-local dependency state (`node_modules`)
is reproduced from the lock on every run, and the pinned opengrep comes from
the tackbox store.
"""

from __future__ import annotations

import functools
import json
import os
import shlex
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "py"))
from tackbox import store

_ROOT = Path(__file__).resolve().parent

_bootstrapped = False
_opengrep_dir: Path | None = None

# The gate runs the pinned engines, whatever the contributor's shell opts into.
os.environ.pop("TACKBOX_USE_INSTALLED", None)
# Children share the store dev.py provisions; the suite's XDG_DATA_HOME
# redirect would otherwise refetch every engine on every run.
os.environ.setdefault(store.STORE_ENV, str(store.store_root()))

# Dirs never walked for suites: VCS, virtualenvs, vendored deps, build output,
# and engines/ (engine pins and license texts, not our tests). egg-info is pruned
# by suffix in _discover.
# .claude and .worktrees hold agent git worktrees (nested checkouts) that would
# otherwise be discovered as bogus duplicate suites.
_PRUNE = {".git", ".claude", ".worktrees", ".venv", "venv", "node_modules", "build", "dist", "target", "engines",
          "__pycache__"}

# The whole gate runs with UTF-8 text I/O: fixtures and engine output are
# UTF-8 by contract, and a cp1252 console (Windows runner default) must not
# leak its code page into pytest's own file writes or any python child.
os.environ["PYTHONUTF8"] = "1"


def _run(cmd: list[str], env: dict[str, str] | None = None) -> int:
    # Windows CreateProcess has no PATHEXT: resolve npm/mvn to their .cmd shims.
    exe = shutil.which(cmd[0])
    return subprocess.run([exe, *cmd[1:]] if exe else cmd, cwd=_ROOT, env=env).returncode


@functools.cache
def _repository_variables() -> frozenset[str]:
    out = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True, check=True
    ).stdout
    return frozenset(out.split())


def _fixture_env() -> dict[str, str]:
    # Fixture git must not address the checkout a hook exports (GIT_DIR, GIT_INDEX_FILE).
    # Fixtures must never send their intentional failures to a real project.
    excluded = _repository_variables() | {"TACKBOX_DSN", "SENTRY_DSN", "GLITCHTIP_DSN"}
    return {name: value for name, value in os.environ.items() if name not in excluded}


def _checkout_env() -> dict[str, str] | None:
    # A linked-worktree hook exports GIT_DIR alone, which makes `uv run --directory py` the work tree.
    if "GIT_DIR" not in os.environ or "GIT_WORK_TREE" in os.environ:
        return None
    return {**os.environ, "GIT_WORK_TREE": str(_ROOT)}


def _bootstrap() -> int:
    global _bootstrapped
    if _bootstrapped:
        return 0
    cmd = ["npm", "ci", "--no-audit", "--no-fund"]
    print(f"dev.py: {shlex.join(cmd)}", flush=True)
    code = _run(cmd)
    if code != 0:
        return code
    _bootstrapped = True
    return 0


def _opengrep_pin() -> dict:
    key = store.platform_key()
    manifest = json.loads((_ROOT / "engines" / "manifest.json").read_text())
    if key not in manifest["platforms"]:
        raise SystemExit(f"dev.py: engines/manifest.json pins no opengrep for {key or sys.platform}")
    return store.platform_tools(key, manifest["platforms"][key])["opengrep"]


def _provision_opengrep() -> int:
    """Fetch the pinned opengrep into the store, check that it runs at its pinned
    version, and put it first on PATH, where the Go wrapper tests find it; lint
    resolves the same entry itself."""
    global _opengrep_dir
    if _opengrep_dir is not None:
        return 0
    try:
        pin = _opengrep_pin()
        entry = store.ensure_tool("opengrep", pin)
    except store.EnginesStoreError as error:
        raise SystemExit(f"dev.py: {error}") from error
    exe = entry / pin["bin_name"]
    result = subprocess.run([str(exe), "--version"], cwd=_ROOT, capture_output=True, text=True,
                            env=_fixture_env())
    if result.returncode != 0 or result.stdout.strip() != pin["version"]:
        print(f"dev.py: {exe} --version exited {result.returncode}: "
              f"{(result.stderr or result.stdout).strip() or 'no output'}; pinned {pin['version']}", flush=True)
        return 2
    os.environ["PATH"] = f"{entry}{os.pathsep}{os.environ.get('PATH', '')}"
    _opengrep_dir = entry
    print(f"dev.py: opengrep {pin['version']} from {entry}", flush=True)
    return 0


def _aggregate(codes: list[int]) -> int:
    return next((c for c in codes if c != 0), 0)


def _discover(name: str, root: Path) -> list[Path]:
    # Auto-discovery per the dev-script spec (no allow/deny list of suites). One
    # walk, prune noise in place (skips descending huge node_modules), sorted for
    # a deterministic runner order.
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _PRUNE and not d.endswith(".egg-info")]
        if name in filenames:
            found.append(Path(dirpath) / name)
    return sorted(found)


def _python_test_dirs(root: Path = _ROOT) -> list[Path]:
    # A discovered pyproject without a tests/ dir is announced and skipped, never
    # silently dropped (the silent coverage hole this discovery closes).
    dirs: list[Path] = []
    for proj in _discover("pyproject.toml", root):
        d = proj.parent
        if (d / "tests").is_dir():
            dirs.append(d)
        else:
            print(f"dev.py: no tests/ in {d.relative_to(root)}, skipped")
    return dirs


def _pom_modules(pom: Path) -> list[str]:
    # <module> children of a reactor pom, read with the POM namespace stripped, so
    # a child a parent already builds is not also run standalone. Malformed xml
    # raises here rather than silently reading zero modules.
    tree = ET.parse(pom).getroot()
    return [el.text.strip() for el in tree.iter()
            if el.tag.rsplit("}", 1)[-1] == "module" and el.text and el.text.strip()]


def _maven_root_poms(root: Path = _ROOT) -> list[Path]:
    poms = _discover("pom.xml", root)
    children = {(pom.parent / mod).resolve() for pom in poms for mod in _pom_modules(pom)}
    return [p for p in poms if p.parent.resolve() not in children]


def _python_runners(root: Path = _ROOT) -> list[list[str]]:
    return [["uv", "run", "--directory", str(d), "--group", "dev", "pytest", "-q"]
            for d in _python_test_dirs(root)]


def _maven_runners(root: Path = _ROOT) -> list[list[str]]:
    # `clean` first: surefire reads test resources from target/, and a fixture
    # deleted in source otherwise survives there as a phantom test case.
    return [["mvn", "-q", "-B", "-f", str(p), "clean", "verify"] for p in _maven_root_poms(root)]


def lint() -> int:
    code = _bootstrap() or _provision_opengrep()
    if code != 0:
        return code
    # tackbox self-lint runs in-tree (dev mode), not `uvx tackbox@latest`: a
    # commit that changes a rule must be validated by that rule from the tree.
    # Lint keeps a hook's GIT_INDEX_FILE: it checks the commit candidate.
    env = _checkout_env()
    return _aggregate(
        [
            _run(["go", "build", "./go/..."], env),
            _run(["go", "vet", "./go/..."], env),
            _run(["uv", "run", "--directory", "py", "python", "-m", "tackbox.cli", "lint", "."], env),
            # Hygiene checks run under uv for pyyaml; the system python3 that runs
            # dev.py has none. hygiene.py stays out of the tackbox package.
            _run(["uv", "run", "--with", "pyyaml", "python", str(_ROOT / "hygiene.py")], env),
        ]
    )


def test() -> int:
    code = _bootstrap() or _provision_opengrep()
    if code != 0:
        return code
    if sys.platform == "win32" and not shutil.which("gcc"):
        print(
            "dev.py: gcc is required on Windows for go test -race; "
            "install gcc and ensure it is on PATH",
            flush=True,
        )
        return 2
    # -count=1 disables the go test cache: golden tests build erclint via a
    # subprocess, so analyzer changes would not otherwise invalidate cached runs.
    # Python and Maven suites are auto-discovered (dev-script spec), so a new
    # nested project or pom is covered with no edit here. `mvn verify` also builds
    # the shaded javalint.jar the thin wheel ships. go/npm self-discover in-tree.
    runners = [_go_test_argv(), ["npm", "test"]]
    runners += _python_runners()
    runners += _maven_runners()
    codes: list[int] = []
    for cmd in runners:
        print(f"dev.py: {shlex.join(cmd)}", flush=True)  # make each discovered suite visible
        codes.append(_run(cmd, _fixture_env()))
    return _aggregate(codes)


def _go_test_argv() -> list[str]:
    return ["go", "test", "-race", "-count=1", "./go/..."]


def e2e() -> int:
    print("no e2e tests found")
    return 0


def check() -> int:
    # Run both so one failing gate never hides the other; aggregate non-zero.
    return _aggregate([lint(), test()])


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=_ROOT, capture_output=True, text=True)


def hook() -> int:
    """Run the tracked .githooks on commit: set the repo's core.hooksPath to the
    relative `.githooks`, which each worktree resolves to its own checkout."""
    current = _git("config", "--show-origin", "--get", "core.hooksPath")
    if current.returncode == 0:
        origin, _, value = current.stdout.rstrip("\n").partition("\t")
        if value == ".githooks":
            print("dev.py: core.hooksPath is already .githooks")
            return 0
        print(f"dev.py: core.hooksPath is already {value} ({origin}); unset it there to use .githooks",
              file=sys.stderr)
        return 2
    hooks_dir = Path(_git("rev-parse", "--git-path", "hooks").stdout.strip())
    hooks_dir = hooks_dir if hooks_dir.is_absolute() else _ROOT / hooks_dir
    active = sorted(p.name for p in hooks_dir.glob("*") if p.is_file() and not p.name.endswith(".sample"))
    if active:
        print(f"dev.py: {hooks_dir} holds hooks that .githooks would replace: {', '.join(active)}; "
              "remove them first (for the pre-commit framework: pre-commit uninstall)", file=sys.stderr)
        return 2
    written = _git("config", "--local", "core.hooksPath", ".githooks")
    if written.returncode != 0:
        print(f"dev.py: git config core.hooksPath failed: {written.stderr.strip()}", file=sys.stderr)
        return written.returncode
    print("dev.py: core.hooksPath set to .githooks")
    return 0


_COMMANDS = {"lint": lint, "test": test, "e2e": e2e, "check": check, "hook": hook}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in _COMMANDS:
        print(f"usage: dev.py {{{'|'.join(_COMMANDS)}}}", file=sys.stderr)
        return 2
    return _COMMANDS[args[0]]()


if __name__ == "__main__":
    sys.exit(main())
