"""Engine registry, dispatch, and parallel subprocess runner.

Two registries share the dispatch shape: DEV_ENGINES (source checkout) and
HERMETIC_ENGINES (installed thin wheel). Both run the third-party engines that
tool() resolves: pinned upstream artifacts from the per-user store (store.py),
a system Node.js that fits, or, with TACKBOX_USE_INSTALLED=1, the tools on PATH.

Signal-killed subprocess exit code is normalized to `128 + sig`
(Python maps signal-kill to `-sig`).
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from . import callable_zones, proc, psgrammar, scopes, shelllint, sources, store
from .gitfiles import GitError
from .hashing import sha256_file, sha256_tree
from .pyrules.codes import CODE_TO_ID, FLAKE8_CODES
from .source_set import (
    files_to_go_packages,
    group_go_packages_by_module,
    module_relative,
)
from .store import EnginesStoreError

# (repo_root, tackbox_root, args, reporters, paths_dir) -> argv.
# reporters = (repo-relative-file, function, kind) triples from .tackbox/reporters.
# paths_dir = a per-run temp dir the builder drops a list-file / @argfile into, so
# the file/package list rides that file, never positional argv (ARG_MAX / E2BIG).
ArgvBuilder = Callable[
    [Path, Path, list[str], "tuple[tuple[str, str, str], ...]", Path], list[str]
]

_TACKBOX_PKG_ROOT = Path(__file__).parent

USE_INSTALLED_ENV = "TACKBOX_USE_INSTALLED"
# The Node.js releases all pinned npm packages support, as [first, end) bounds.
NODE_RANGE = "^22.18.0 || >=24.0.0"
_NODE_BOUNDS = (((22, 18, 0), (23, 0, 0)), ((24, 0, 0), None))
# Pinned by setup.py's ast-grep-cli dependency and the Android crate pin.
AST_GREP_VERSION = "0.51.4"
# What tackbox's ESLint wrapper and preset load from the npm packages.
NPM_MODULES = ("eslint", "espree", "@typescript-eslint/parser", "@typescript-eslint/eslint-plugin",
               "svelte-eslint-parser")
# argv[1]: the module names as JSON; argv[2]: the file to resolve them from.
_RESOLVE_MODULES_JS = (
    "const resolve = require('module').createRequire(process.argv[2]).resolve;"
    "process.stdout.write(JSON.stringify(JSON.parse(process.argv[1]).filter(name => {"
    "try { resolve(name); return false } catch { return true } })))"
)


@dataclass(frozen=True)
class Tool:
    """The executable that runs one third-party engine, and where it came from."""

    name: str
    path: Path
    version: str
    # "store" (a pinned upstream artifact), "system" (a PATH Node.js that fits),
    # "python" (ast-grep from tackbox's own Python dependency) or "installed"
    # (from PATH under TACKBOX_USE_INSTALLED).
    origin: str
    entry: Path | None = None


_tools: dict[str, Tool | EnginesStoreError] = {}
_tools_lock = threading.RLock()


def is_hermetic() -> bool:
    """True when running from an installed thin wheel, False in a source checkout.

    engines.json is baked into the wheel and absent from a clean checkout, but a
    local `build_wheels.py` run leaves a gitignored copy behind - so presence
    alone is not enough. A checkout is the tree whose repo root (two levels up)
    still carries the engine sources and dev.py; a site-packages install never
    does.
    """
    if not (_TACKBOX_PKG_ROOT / "engines.json").is_file():
        return False
    repo = _TACKBOX_PKG_ROOT.parent.parent
    if (repo / "dev.py").is_file() and (repo / "go").is_dir():
        return False
    return True


def use_installed() -> bool:
    value = os.environ.get(USE_INSTALLED_ENV, "")
    if value not in ("", "0", "1"):
        raise EnginesStoreError(f"{USE_INSTALLED_ENV} must be 1 or unset, got {value!r}")
    return value == "1"


def tool_pins() -> dict:
    """This platform's engine pins: the wheel's copy, else the checkout manifest."""
    detected = store.platform_key()
    if is_hermetic():
        data = load_engines_json()
        if detected and data["platform"] != detected:
            raise EnginesStoreError(
                f"platform drift: this wheel pins engines for {data['platform']!r} but this "
                f"host resolves to {detected!r} (wrong wheel installed, or an emulated interpreter?)"
            )
        return data["tools"]
    if detected is None:
        raise EnginesStoreError(f"no engine pins for {sys.platform}/{platform.machine()}")
    return _checkout_tools(detected)


def _checkout_tools(key: str) -> dict:
    manifest = _TACKBOX_PKG_ROOT.parent.parent / "engines" / "manifest.json"
    platforms = json.loads(manifest.read_text(encoding="utf-8"))["platforms"]
    if key not in platforms:
        raise EnginesStoreError(f"{manifest} pins no engines for {key}")
    return store.platform_tools(key, platforms[key])


def _vendor_dir() -> Path:
    """The pinned npm lockfile's directory: the wheel's copy, else the checkout's."""
    return _TACKBOX_PKG_ROOT / "vendor" if is_hermetic() else _TACKBOX_PKG_ROOT.parent.parent / "engines" / "vendor"


def tool(name: str) -> Tool:
    """Resolve once per process, caching failures too so lint passes do not retry downloads."""
    with _tools_lock:
        if name not in _tools:
            try:
                _tools[name] = _resolve(name)
            except EnginesStoreError as error:
                _tools[name] = error
                raise
        resolved = _tools[name]
        if isinstance(resolved, EnginesStoreError):
            raise resolved
        return resolved


def prepare_tools(
    plan: list[tuple["EngineSpec", list[str]]], failed: list["EngineResult"]
) -> list[tuple["EngineSpec", list[str]]]:
    """Resolve the dispatched engines' tools before the parallel run, so a
    first-run fetch happens once and the worker threads find it in place. Return
    the engines that can run; `failed` receives a result for each other one."""
    ready = []
    for engine, args in plan:
        with recorded_failure(engine.id, args, failed):
            for name in engine.tools:
                tool(name)
            ready.append((engine, args))
    return ready


def tool_env(names: tuple[str, ...]) -> dict[str, str] | None:
    # A child resolving the grammar may have a different working directory.
    added = {}
    if "npm-packages" in names:
        added["NODE_PATH"] = str(tool("npm-packages").path)
    if psgrammar.NAME in names:
        added[store.STORE_ENV] = str(store.store_root())
    return {**os.environ, **added} if added else None


def probe_version(path: Path) -> str:
    """The first `X.Y.Z` that `path --version` prints."""
    try:
        completed = proc.run([str(path), "--version"], capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as error:
        raise EnginesStoreError(f"cannot run {path} --version: {error}") from error
    match = re.search(r"\d+\.\d+\.\d+", completed.stdout + completed.stderr)
    if completed.returncode != 0 or match is None:
        detail = (completed.stderr or completed.stdout).strip() or "no output"
        raise EnginesStoreError(
            f"cannot determine the version of {path}: exit {completed.returncode}; {detail}"
        )
    return match.group()


def node_fits(version: str) -> bool:
    parts = tuple(int(part) for part in version.split("."))
    return any(low <= parts and (high is None or parts < high) for low, high in _NODE_BOUNDS)


def _resolve(name: str) -> Tool:
    if name == "node":
        return _resolve_node()
    if name == "npm-packages":
        return _resolve_npm_packages()
    if name == "ast-grep":
        return _resolve_ast_grep()
    if name == psgrammar.NAME:
        return psgrammar.resolve()
    pin = tool_pins()[name]
    if use_installed():
        return _installed(name, pin["version"])
    entry = store.ensure_tool(name, pin)
    return Tool(name, entry / pin["bin_name"], pin["version"], "store", entry)


def _installed(name: str, pinned: str | None, outside: Path | None = None) -> Tool:
    """`name` on PATH, skipping the PATH entries for the directory `outside`."""
    found = store.which(name, path=None if outside is None else _path_outside(outside))
    if found is None:
        where = "on PATH" if outside is None else f"on PATH outside tackbox's environment {outside}"
        raise EnginesStoreError(
            f"{USE_INSTALLED_ENV}=1 but {name} is not {where}; install it, or unset "
            f"{USE_INSTALLED_ENV} to use the pinned one"
        )
    version = probe_version(found)
    if pinned is None:
        note = "(no build of it is pinned for this platform)"
    elif version == pinned:
        note = "matches the pin"
    else:
        note = f"differs from the pinned {pinned}"
    sys.stderr.write(f"tackbox: {USE_INSTALLED_ENV}: {name} {version} at {found} {note}\n")
    return Tool(name, found, version, "installed")


def _path_outside(directory: Path) -> str:
    return os.pathsep.join(entry for entry in os.environ.get("PATH", "").split(os.pathsep)
                           if not (os.path.isdir(entry) and os.path.samefile(entry, directory)))


def _system_node() -> Tool | None:
    """The PATH node when its version fits NODE_RANGE."""
    found = store.which("node")
    if found is None:
        return None
    version = probe_version(found)
    return Tool("node", found, version, "system") if node_fits(version) else None


def _resolve_node() -> Tool:
    pin = tool_pins().get("node")
    if use_installed():
        return _installed("node", pin["version"] if pin else None)
    system = _system_node()
    if system is not None:
        return system
    if pin is None:
        raise EnginesStoreError(
            f"tackbox needs Node.js {NODE_RANGE} on PATH on this platform, and "
            f"{store.which('node') or 'no node'} does not fit; install it (Termux: pkg install nodejs-lts)"
        )
    return _pinned_node(pin)


def _pinned_node(pin: dict) -> Tool:
    entry = store.ensure_tool("node", pin)
    return Tool("node", entry / pin["bin_name"], pin["version"], "store", entry)


def _npm_command(node: Tool) -> tuple[list[str], dict[str, str]]:
    """The npm that installs the pinned packages for `node`: the npm beside a PATH
    node or on PATH, else the one in the pinned Node.js build, fetched for it.
    Android has no such build, so its npm must be installed."""
    pin = tool_pins().get("node")
    if node.origin != "store":
        path = f"{node.path.parent}{os.pathsep}{os.environ.get('PATH', '')}"
        found = store.which("npm", path=path)
        if found is not None:
            return [str(found)], {**os.environ, "PATH": path}
        if pin is None:
            raise EnginesStoreError(
                f"node {node.version} at {node.path} has no npm beside it or on PATH to install "
                f"tackbox's pinned npm packages; install npm (Termux: pkg install npm)"
            )
        node = _pinned_node(pin)
    path = f"{node.path.parent}{os.pathsep}{os.environ.get('PATH', '')}"
    return [str(node.path), str(node.entry / pin["npm_cli"])], {**os.environ, "PATH": path}


def _resolve_npm_packages() -> Tool:
    node = tool("node")
    lock_dir = _vendor_dir()
    entry = store.ensure_npm(lock_dir, lambda: _npm_command(node))
    return Tool("npm-packages", entry / "node_modules", _lock_version(lock_dir, "eslint"), "store", entry)


def _lock_version(lock_dir: Path, package: str) -> str:
    path = lock_dir / "package-lock.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))["packages"][f"node_modules/{package}"]["version"]
    except (OSError, ValueError, KeyError) as error:
        raise EnginesStoreError(f"cannot read the {package} version from {path}: {error!r}") from error


def unresolvable_npm_modules() -> list[str]:
    """The NPM_MODULES the selected Node.js cannot resolve from the npm packages,
    resolving them from the wrappers' own location as the wrappers do."""
    node = tool("node")
    failed = f"node {node.version} at {node.path} could not resolve the npm modules"
    try:
        completed = proc.run(
            [str(node.path), "-e", _RESOLVE_MODULES_JS, json.dumps(NPM_MODULES),
             str(_hermetic_rule_script("tackbox-eslint.js"))],
            env=tool_env(("npm-packages",)), capture_output=True, timeout=120,
        )
        missing = json.loads(completed.stdout) if completed.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise EnginesStoreError(f"{failed}: {error}") from error
    if not isinstance(missing, list):
        detail = (completed.stderr or completed.stdout).strip() or "no output"
        raise EnginesStoreError(f"{failed} (exit {completed.returncode}): {detail}")
    return missing


def fetch_all() -> list[Tool]:
    """Every store entry this platform's runs can need, the pinned Node.js build
    included even where a PATH node fits: a copy of the store then serves a
    machine of the same platform without network or a fitting Node.js."""
    fetched = []
    for name, pin in tool_pins().items():
        entry = store.ensure_tool(name, pin)
        # The PowerShell grammar is a package directory, not an executable.
        fetched.append(Tool(name, entry / pin.get("bin_name", ""), pin["version"], "store", entry))
    return [*fetched, tool("npm-packages")]


def _resolve_ast_grep() -> Tool:
    # An unactivated venv keeps its console scripts off PATH, so look beside the interpreter.
    beside = Path(sys.executable).with_name(exe_name("ast-grep"))
    if use_installed():
        # uvx puts the directory of the ast-grep-cli dependency (none on Android) first on PATH.
        own = None if "ast-grep" in tool_pins() else beside.parent
        return _installed("ast-grep", AST_GREP_VERSION, own)
    if beside.is_file():
        return Tool("ast-grep", beside, AST_GREP_VERSION, "python")
    # Android has no ast-grep-cli wheel; its pin builds the crate instead.
    pin = tool_pins().get("ast-grep")
    if pin is None:
        raise EnginesStoreError(
            f"ast-grep is not beside the Python interpreter ({beside}), where tackbox's "
            f"ast-grep-cli dependency installs it; reinstall tackbox"
        )
    entry = store.ensure_tool("ast-grep", pin)
    return Tool("ast-grep", entry / pin["bin_name"], pin["version"], "store", entry)


def exe_name(name: str) -> str:
    return f"{name}.exe" if sys.platform.startswith("win") else name


@dataclass(frozen=True)
class EngineSpec:
    id: str
    extensions: frozenset[str]
    build_argv: ArgvBuilder
    # Scripts can be selected by shebang rather than extension.
    languages: frozenset[str] = frozenset()
    # If True, `.go` files are collapsed to package dirs before argv assembly.
    package_mode: bool = False
    # Per-path predicate applied after extension match; drop when False.
    # Used to encode language conventions like Go's `testdata/` exclusion.
    path_filter: Callable[[str], bool] = lambda _p: True
    # --machine adds checked-file records even for engines that always emit JSON.
    machine_flag: bool = False
    # Opengrep honors no markers, so the marker pass can skip it.
    judges_markers: bool = True
    # Included in the per-file content cache. jscpd is False: duplication is
    # cross-file, so a per-file key is false by construction - it always runs
    # and never writes clean markers.
    cacheable: bool = True
    # Receives the whole-tree link-target inventory as `--repo-root` +
    # `--link-targets-from` (the runner appends them post-build). tackbox-mdlint
    # only: its cross-file link rule needs targets outside the linted scope.
    wants_link_targets: bool = False
    # An engine with its own cache must disable it unless given --cache-dir.
    own_cache: bool = False
    # The third-party tools it runs (see tool()), resolved before dispatch.
    tools: tuple[str, ...] = ()
    # Reuse both output formats to avoid sending duplicate defect reports.
    shared: bool = False


@dataclass(frozen=True)
class EngineOutput:
    scope: str
    targets: tuple[str, ...]
    exit_code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class EngineResult:
    engine_id: str
    exit_code: int
    stdout: str
    stderr: str
    outputs: tuple[EngineOutput, ...] = ()
    # Paths as emitted by the engine, not necessarily repo-relative.
    checked: frozenset[str] = frozenset()
    text: str | None = None

    def runs(self) -> tuple[EngineOutput, ...]:
        """The separate runs behind this result: one per Go module, else one."""
        return self.outputs or (EngineOutput(".", (), self.exit_code, self.stdout, self.stderr),)


SharedRuns = dict[tuple[EngineSpec, tuple[str, ...]], EngineResult]


def merge_results(engine_id: str, parts: list[EngineResult]) -> EngineResult:
    """One result of an engine whose Go modules succeeded and failed apart."""
    return EngineResult(
        engine_id,
        max((part.exit_code for part in parts), default=0),
        "".join(part.stdout for part in parts),
        "".join(part.stderr if part.stderr.endswith("\n") else part.stderr + "\n"
                for part in parts if part.stderr),
        tuple(run for part in parts for run in part.runs()),
        frozenset().union(*(part.checked for part in parts)),
    )


def run_failed(engine_id: str, run: EngineOutput) -> bool:
    """Whether a machine-mode run exited with more than findings to report:
    erclint and javalint exit 0 with findings, every other engine 1."""
    if run.exit_code != 1 or engine_id in ("erclint", "javalint"):
        return run.exit_code != 0
    return all(f.suppressed for f in located_findings(engine_id, run.stdout, Path(".")))


@contextmanager
def recorded_failure(
    engine_id: str, args: list[str], failed: list[EngineResult], module: str | None = None,
    also: tuple[type[Exception], ...] = (),
):
    """Turn a missing or broken dependency met in the block into a failing result
    of `engine_id`, so that it neither stops the other engines, or the engine's
    other Go modules when the block serves one `module`, nor reads as clean."""
    try:
        yield
    except (
        EnginesStoreError,
        GitError,
        scopes.ScopesError,
        OSError,
        UnicodeDecodeError,
        subprocess.SubprocessError,
        proc.ChildStreamError,
        *also,
    ) as error:
        # no-report: the failing result carries the reason to every lint and hook verdict
        where = "" if module is None else f" in module {module}"
        stderr = f"tackbox: {engine_id} failed{where}: {error}\n"
        output = EngineOutput(module or _common_scope(args), tuple(args), 2, "", stderr)
        failed.append(EngineResult(engine_id, 2, "", stderr, (output,)))


def _common_scope(args: list[str]) -> str:
    return os.path.commonpath(args).replace(os.sep, "/") or "."


def normalize_exit_code(rc: int) -> int:
    if rc < 0:
        return 128 + (-rc)
    return rc


def dispatch(
    files: list[str], engines: list[EngineSpec], root: Path, failed: list[EngineResult]
) -> list[tuple[EngineSpec, list[str]]]:
    """Pair each engine with the subset of files it lints.

    Order of the returned list follows `engines`. Engines with no matching
    files are dropped; engines in package_mode receive package dirs, not
    files. `failed` receives a result for each file whose language cannot be read.
    """
    languages: dict[str, str | None] = {}
    if any(engine.languages for engine in engines):
        for file in files:
            with recorded_failure("sources", [file], failed):
                languages[file] = sources.file_language(root, file)
    plan: list[tuple[EngineSpec, list[str]]] = []
    for engine in engines:
        subset = [f for f in files if _lints(engine, f, languages.get(f))]
        if not subset:
            continue
        args = files_to_go_packages(subset) if engine.package_mode else subset
        if not args:
            continue
        plan.append((engine, args))
    return plan


def lintable(rel_path: str, engines: list[EngineSpec], language: str | None) -> bool:
    """Use dispatch's file selection for marker gates, including Windows hook paths (D012)."""
    rel_path = rel_path.replace("\\", "/")
    return any(_lints(engine, rel_path, language) for engine in engines)


def _lints(engine: EngineSpec, path: str, language: str | None) -> bool:
    return (_has_ext(path, engine.extensions) or language in engine.languages) and engine.path_filter(path)


@dataclass(frozen=True)
class EngineRun:
    """Everything one engine invocation needs, bundled so it flows unchanged
    from run_engines through the dispatch helpers (frozen: read-only en route)."""

    engine: EngineSpec
    args: list[str]
    repo_root: Path
    tackbox_root: Path
    reporters: tuple[tuple[str, str, str], ...] = ()
    machine: bool = False
    link_targets: tuple[tuple[str, str], ...] = ()
    cache_dir: Path | None = None


def run_engines(
    plan: list[tuple[EngineSpec, list[str]]],
    repo_root: Path,
    tackbox_root: Path,
    reporters: tuple[tuple[str, str, str], ...] = (),
    machine: bool = False,
    link_targets: tuple[tuple[str, str], ...] = (),
    shared_runs: SharedRuns | None = None,
    cache_dir: Path | None = None,
) -> list[EngineResult]:
    """Run each dispatched engine as a subprocess in parallel.

    machine=True asks every machine-capable engine for the internal
    one-JSON-object-per-finding output instead of its human format.
    link_targets is the whole-tree link inventory, appended as flags for the
    engine that wants it (tackbox-mdlint).
    Share `shared_runs` across passes of one lint invocation only.
    `cache_dir` holds a subdirectory per engine with its own cache; None turns
    those caches off.
    """
    if shared_runs is None:
        shared_runs = {}
    results = [shared_runs[key] for engine, args in plan if (key := (engine, tuple(args))) in shared_runs]
    plan = [(engine, args) for engine, args in plan if (engine, tuple(args)) not in shared_runs]
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(plan) or 1) as pool:
        futures = [
            pool.submit(
                _run_one,
                EngineRun(engine, args, repo_root, tackbox_root, reporters, machine, link_targets, cache_dir),
            )
            for engine, args in plan
        ]
        for (engine, args), future in zip(plan, futures):
            with recorded_failure(engine.id, args, results):
                results.append(future.result())
            if engine.shared:
                shared_runs[engine, tuple(args)] = results[-1]
    if not machine:
        results = [_console_format(result) for result in results]
    return sorted(results, key=lambda r: r.engine_id)


def _console_format(result: EngineResult) -> EngineResult:
    if result.text is None:
        return result
    return replace(result, stdout=result.text,
                   outputs=tuple(replace(run, stdout=result.text) for run in result.outputs))


_CONSOLE_TEXT = "console.txt"


def _machine_argv(engine: EngineSpec, argv: list[str], machine: bool) -> list[str]:
    return [*argv, "--machine"] if machine and engine.machine_flag else argv


def _link_target_argv(
    run: EngineRun, argv: list[str], paths_dir: Path
) -> list[str]:
    """Append the mandatory `--repo-root` / `--link-targets-from` flags for the
    engine that wants the link inventory (tackbox-mdlint). The inventory rides a
    list-file (LF, one `<kind>\\t<path>` per line) so a large repo stays under
    ARG_MAX, mirroring --files-from."""
    if not run.engine.wants_link_targets:
        return argv
    listfile = _write_link_targets_file(paths_dir, run.link_targets)
    return [*argv, "--repo-root", str(run.repo_root), "--link-targets-from", listfile]


def _own_cache_argv(run: EngineRun, argv: list[str]) -> list[str]:
    if run.cache_dir is None or not run.engine.own_cache:
        return argv
    return [*argv, "--cache-dir", str(run.cache_dir / run.engine.id)]


def _run_one(run: EngineRun) -> EngineResult:
    if run.engine.package_mode:
        return _run_per_module(run)
    env = tool_env(run.engine.tools)
    machine = run.machine or run.engine.shared
    # The temp dir holds the engine's list-file / @argfile; it must outlive the
    # subprocess and is torn down once the child has read it.
    with tempfile.TemporaryDirectory(prefix="tackbox-argv-") as paths_dir:
        argv = _machine_argv(
            run.engine,
            run.engine.build_argv(
                run.repo_root, run.tackbox_root, run.args, run.reporters, Path(paths_dir)
            ),
            machine,
        )
        argv = _own_cache_argv(run, _link_target_argv(run, argv, Path(paths_dir)))
        completed = proc.run_bytes(
            argv,
            cwd=run.repo_root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        console = Path(paths_dir) / _CONSOLE_TEXT
        text = proc.decode(console.read_bytes()) if console.is_file() else None
    stdout, stderr = proc.decode(completed.stdout), proc.decode(completed.stderr)
    code = normalize_exit_code(completed.returncode)
    result = EngineResult(run.engine.id, code, stdout, stderr, text=text)
    if machine or run.engine.id in ("javalint", "pyrules"):
        result = normalize_erclint_result(result)
    return replace(result, outputs=(EngineOutput(_common_scope(run.args), tuple(run.args), result.exit_code,
                                               result.stdout, result.stderr),))


def _run_per_module(run: EngineRun) -> EngineResult:
    """One subprocess per Go module, cwd at the module root.

    `go list`-style patterns resolve against the module containing cwd,
    so packages from different modules cannot share one invocation. A module
    whose run fails or cannot start leaves the others' results in place.
    """
    groups, orphans = group_go_packages_by_module(
        run.args, lambda d: (run.repo_root / d / "go.mod").is_file()
    )
    env = tool_env(run.engine.tools)
    parts: list[EngineResult] = []
    # One temp dir for the whole per-module fan-out; each module drops its own
    # list-file into it (mkstemp keeps names unique), all torn down at the end.
    with tempfile.TemporaryDirectory(prefix="tackbox-argv-") as paths_dir:
        for module in sorted(groups):
            with recorded_failure(run.engine.id, groups[module], parts, module):
                rel = [module_relative(module, p) for p in groups[module]]
                argv = _machine_argv(
                    run.engine,
                    run.engine.build_argv(
                        run.repo_root, run.tackbox_root, rel, run.reporters, Path(paths_dir)
                    ),
                    run.machine,
                )
                completed = proc.run_bytes(
                    argv,
                    cwd=run.repo_root / module,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                result = normalize_erclint_result(EngineResult(
                    run.engine.id, normalize_exit_code(completed.returncode),
                    proc.decode(completed.stdout), proc.decode(completed.stderr),
                ))
                if result.exit_code != 0 and not only_compile_breaks(result):
                    where = f"tackbox: {run.engine.id} failed in module {module} (exit {result.exit_code})\n"
                    result = replace(result, stderr=where + result.stderr)
                parts.append(replace(result, outputs=(EngineOutput(
                    module, tuple(groups[module]), result.exit_code, result.stdout, result.stderr),)))
    result = merge_results(run.engine.id, parts)
    skipped = "".join(f"no enclosing go.mod, skipped: {pkg}\n" for pkg in orphans)
    return replace(result, stderr=result.stderr + skipped)


_CHECKED_RECORD = '{"checked":'


def _take_checked(result: EngineResult) -> EngineResult:
    if _CHECKED_RECORD not in result.stdout:
        return result
    lines: dict[bool, list[str]] = {True: [], False: []}
    for line in result.stdout.split("\n"):
        lines[line.startswith(_CHECKED_RECORD)].append(line)
    return replace(result, stdout="\n".join(lines[False]),
                   checked=frozenset(json.loads(line)["checked"] for line in lines[True]))


def _valid_suppression(item: dict) -> bool:
    # The string "false" is truthy in Python.
    kind, line = item.get("marker_kind"), item.get("marker_line")
    return (type(item.get("suppressed", False)) is bool and (kind is None or isinstance(kind, str))
            and (line is None or type(line) is int))


def _is_record(engine_id: str, line: str) -> bool:
    if engine_id in ("erclint", "javalint"):  # their findings are one JSON tree
        return line.startswith(_CHECKED_RECORD)
    return line.startswith("{") if engine_id == "pyrules" else line.strip() != ""


def _check_record(line: str) -> None:
    record = json.loads(line)
    if not isinstance(record, dict):
        raise ValueError("invalid record")
    if line.startswith(_CHECKED_RECORD):
        valid = isinstance(record["checked"], str) and record["checked"] != ""
    else:
        rule, file, number, message = (record.get(key) for key in ("rule", "file", "line", "message"))
        valid = (isinstance(rule, str) and rule != "" and (file is None or isinstance(file, str))
                 and (number is None or (type(number) is int and number > 0))
                 and (message is None or isinstance(message, str)) and _valid_suppression(record))
    if not valid:
        raise ValueError("invalid record")


def _drop_invalid_records(result: EngineResult) -> EngineResult:
    """Preserve object identity on success and valid records on failure."""
    kept: list[str] = []
    problems: list[str] = []
    for line in result.stdout.split("\n"):
        try:
            if _is_record(result.engine_id, line):
                _check_record(line)
        except ValueError as error:
            # no-report: the failing result names the record beside the valid ones
            problems.append(f"{error}: {line[:200]}")
            continue
        kept.append(line)
    if not problems:
        return result
    more = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
    return replace(result, exit_code=max(result.exit_code, 2), stdout="\n".join(kept),
                   stderr=result.stderr + f"tackbox: invalid {result.engine_id} output: {problems[0]}{more}\n")


def normalize_erclint_result(result: EngineResult) -> EngineResult:
    """Validate engine output and prefer ERC011's widest loaded test variant.

    Analyzer failures remain in stdout and make the engine result fail.
    """
    try:
        valid = _drop_invalid_records(result)
        # A dropped record can be the finding that a marker suppressed.
        result = _take_checked(result) if valid is result else replace(_take_checked(valid), checked=frozenset())
        if result.engine_id not in ("erclint", "javalint"):
            if (result.engine_id == "pyrules" and result.stdout.strip()
                    and not pyrules_located_findings(result.stdout, Path("."))):
                raise ValueError("no parseable flake8 findings")
            return result
        docs = list(iter_json_objects(result.stdout))
        widest: set[str] = set()
        errors: dict[str, dict[str, set[str]]] = {}
        for doc in docs:
            if not isinstance(doc, dict):
                raise ValueError("expected a package object")
            for pkg, analyzers in doc.items():
                if not isinstance(analyzers, dict):
                    raise ValueError(f"expected analyzers for {pkg!r}")
                for analyzer, payload in analyzers.items():
                    if isinstance(payload, dict) and isinstance(payload.get("error"), str):
                        errors.setdefault(erclint_base_import_path(pkg), {}).setdefault(payload["error"], set()).add(analyzer)
                        continue
                    if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
                        raise ValueError(f"invalid {analyzer!r} payload for {pkg!r}")
                    if any(not isinstance(item.get("posn", ""), str)
                           or not isinstance(item.get("message", ""), str)
                           or not _valid_suppression(item) for item in payload):
                        raise ValueError(f"invalid {analyzer!r} diagnostic for {pkg!r}")
                    if result.engine_id != "erclint" or analyzer != "unusedparams":
                        continue
                    for item in payload:
                        if "record" in item:
                            if item != {"record": "erc011-package-variant-v1", "variant": "internal-test"}:
                                raise ValueError(f"invalid ERC011 presence record for {pkg!r}")
                            widest.add(pkg)
                        elif item.get("variant") not in ("plain", "internal-test", "external-test"):
                            raise ValueError(f"invalid ERC011 variant for {pkg!r}")
                        elif not isinstance(item.get("posn"), str) or not isinstance(item.get("message"), str):
                            raise ValueError(f"invalid ERC011 diagnostic for {pkg!r}")
        normalized: dict = {}
        for doc in docs:
            for pkg, analyzers in doc.items():
                for analyzer, payload in analyzers.items():
                    if result.engine_id == "erclint" and analyzer == "unusedparams" and isinstance(payload, list):
                        payload = [{key: value for key, value in item.items() if key != "variant"}
                                   for item in payload if "record" not in item
                                   and not (item["variant"] == "plain" and pkg in widest)]
                    if not payload:
                        continue
                    merged = normalized.setdefault(pkg, {})
                    if analyzer not in merged:
                        merged[analyzer] = payload
                    elif isinstance(payload, list) and isinstance(merged[analyzer], list):
                        merged[analyzer].extend(payload)
                    elif merged[analyzer] != payload:
                        raise ValueError(f"conflicting {analyzer!r} payloads for {pkg!r}")
    except (ValueError, TypeError, AttributeError, KeyError) as error:
        # no-report: malformed engine output returns a failing result with the parse error on stderr
        return replace(result, exit_code=(max(result.exit_code, 2) if result.engine_id == "erclint"
                                         else result.exit_code or 2), stdout="", checked=frozenset(),
                       stderr=result.stderr + f"tackbox: invalid {result.engine_id} output: {error}\n")
    stderr = result.stderr
    for pkg, failures in errors.items():
        if result.engine_id == "erclint" and all(map(_compile_caused, failures)):
            stderr += f"tackbox: erclint skipped {pkg}: package does not compile\n"
            continue
        details = "; ".join(f"{', '.join(sorted(analyzers))}: {' '.join(error.split())}"
                            for error, analyzers in failures.items())
        stderr += f"tackbox: {result.engine_id} analyzers failed for {pkg!r}: {details}\n"
    stdout = json.dumps(normalized, indent="\t") + "\n" if normalized else ""
    code = max(result.exit_code, int(bool(errors)))
    # Go and Java can emit checked paths before a later analyzer fails.
    checked = frozenset() if code or errors else result.checked
    return replace(result, exit_code=code, stdout=stdout, stderr=stderr, checked=checked)


def parse_erclint_findings(raw: str, *, allow_errors: bool = False) -> list[dict]:
    """Flatten erclint's -json output into a list of findings.

    Empty input, blank input, or JSON `{}` yield an empty list. Multiple
    concatenated JSON objects (one per module run) are merged - import
    paths are globally unique. Analyzer load errors raise ValueError by default;
    located renderers pass allow_errors after the raw engine boundary has
    already made the run fail and reported the error.
    """
    text = raw.strip()
    if not text:
        return []
    findings: list[dict] = []
    for doc in iter_json_objects(text):
        for pkg, analyzers in doc.items():
            for analyzer, payload in analyzers.items():
                if isinstance(payload, dict) and "error" in payload:
                    if allow_errors:
                        continue
                    raise ValueError(
                        f"erclint analyzer {analyzer!r} failed for {pkg!r}: "
                        f"{payload['error']}"
                    )
                for item in payload:
                    findings.append({"pkg": pkg, "analyzer": analyzer, **item})
    return findings


COMPILE_SKIP = "analysis skipped due to errors in package"


def _compile_caused(error: str) -> bool:
    return error == COMPILE_SKIP or error.startswith("failed prerequisites:")


def only_compile_breaks(run: EngineOutput | EngineResult) -> bool:
    """Whether an erclint run fell short only of packages that do not compile."""
    errors = [
        payload["error"] for doc in iter_json_objects(run.stdout) for analyzers in doc.values()
        for payload in analyzers.values() if isinstance(payload, dict) and "error" in payload
    ]
    return run.exit_code == 1 and COMPILE_SKIP in errors and all(map(_compile_caused, errors))


def erclint_base_import_path(pkg: str) -> str:
    """Base import path for an erclint result key.

    erclint keys a test-file result under a `.test` binary variant of the
    package. Observed forms: `foo` (normal), `foo [foo.test]` (in-package test),
    `foo.test` (the test main), and `foo_test [foo.test]` (external test
    package). For a bracketed key the pre-bracket text is unreliable - it is
    `foo_test`, not the base, for an external test - so the base is taken from
    the bracket CONTENT (the `.test` binary path), with the trailing `.test`
    stripped; the same strip recovers the base from a bare `foo.test`. All four
    forms collapse to `foo`, so a test-file finding attributes to its package.
    """
    start = pkg.find(" [")
    if start != -1:
        end = pkg.find("]", start)
        base = pkg[start + 2 : end if end != -1 else len(pkg)]
    else:
        base = pkg
    if base.endswith(".test"):
        base = base[: -len(".test")]
    return base


def erclint_compile_broken_pkgs(stdout: str) -> list[str]:
    """Base packages whose erclint run was skipped because they do not compile.
    The `pkg`, `pkg [pkg.test]`, `pkg.test`, and `pkg_test [pkg.test]` variants
    collapse to one entry (via erclint_base_import_path)."""
    bases: list[str] = []
    seen: set[str] = set()
    for doc in iter_json_objects(stdout):
        for pkg, analyzers in doc.items():
            if not any(
                isinstance(p, dict) and p.get("error") == COMPILE_SKIP
                for p in analyzers.values()
            ):
                continue
            base = erclint_base_import_path(pkg)
            if base not in seen:
                seen.add(base)
                bases.append(base)
    return bases


def iter_json_objects(text: str):
    """Iterate over concatenated top-level JSON objects in `text`."""
    decoder = json.JSONDecoder()
    idx = 0
    n = len(text)
    while idx < n:
        while idx < n and text[idx].isspace():
            idx += 1
        if idx >= n:
            break
        obj, end = decoder.raw_decode(text, idx)
        yield obj
        idx = end


@dataclass(frozen=True)
class Finding:
    """A located finding for the hook's diff-scope. file/line are None when the
    engine could not attribute a location; the caller over-reports such a
    finding rather than dropping it."""

    rule: str
    file: str | None
    line: int | None
    message: str | None = None
    suppressed: bool = False
    marker_kind: str | None = None
    marker_line: int | None = None

    def marker_key(self) -> tuple[str | None, int | None, str | None]:
        return self.file, self.marker_line, self.marker_kind


def parse_machine_findings(stdout: str) -> list[Finding]:
    """Parse the internal one-JSON-object-per-line machine output. Bins emit
    valid JSON per finding; a missing file/line becomes None (location
    unknown)."""
    out: list[Finding] = []
    # splitlines() would split JSON strings containing U+2028.
    for line in stdout.split("\n"):
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        out.append(
            Finding(
                rule=obj.get("rule") or "",
                file=obj.get("file"),
                line=obj.get("line"),
                message=obj.get("message") or None,
                suppressed=obj.get("suppressed", False),
                marker_kind=obj.get("marker_kind"),
                marker_line=obj.get("marker_line"),
            )
        )
    return out


def _split_posn(posn: str) -> tuple[str | None, int | None]:
    # erclint posn is `path:line:col`; rsplit from the right keeps a Windows
    # drive colon intact. An unexpected shape yields a location-unknown finding.
    parts = posn.rsplit(":", 2)
    if len(parts) == 3 and parts[1].isdigit():
        return parts[0], int(parts[1])
    return None, None


def erclint_located_findings(stdout: str, repo_root: Path) -> list[Finding]:
    """Located findings from erclint's -json tree, one per physical diagnostic.

    go analysis loads a package together with its test variants, so a non-test
    file is analyzed once per variant and the same diagnostic arrives under both
    `pkg` and `pkg [pkg.test]`; (analyzer, posn, message) is the diagnostic's
    identity, so the variant repeat is dropped.
    """
    out: list[Finding] = []
    seen: set[tuple[str, str, str]] = set()
    for f in parse_erclint_findings(stdout, allow_errors=True):
        rule, posn = f.get("analyzer", ""), f.get("posn", "")
        message = f.get("message") or None
        key = (rule, posn, message or "")
        if key in seen:
            continue
        seen.add(key)
        path, line = _split_posn(posn)
        # Located files are POSIX; relpath hands back `\` on Windows.
        rel = (
            os.path.relpath(path, repo_root).replace(os.sep, "/")
            if path is not None
            else None
        )
        out.append(Finding(
            rule=rule, file=rel, line=line, message=message,
            suppressed=f.get("suppressed", False), marker_kind=f.get("marker_kind"),
            marker_line=f.get("marker_line"),
        ))
    return out


def javalint_located_findings(stdout: str, _repo_root: Path) -> list[Finding]:
    """javalint's JSON outer key is the repo-relative file it was handed (python
    passes repo-relative paths, cwd at the repo root), so - unlike erclint's
    absolute posn - the file is taken verbatim, no relpath. Only the line comes
    from posn."""
    out: list[Finding] = []
    for f in parse_erclint_findings(stdout, allow_errors=True):
        _, line = _split_posn(f.get("posn", ""))
        out.append(
            Finding(
                rule=f.get("analyzer", ""), file=f.get("pkg"), line=line,
                message=f.get("message") or None,
                suppressed=f.get("suppressed", False), marker_kind=f.get("marker_kind"),
                marker_line=f.get("marker_line"),
            )
        )
    return out


# The path is non-greedy so a Windows drive colon stays with the file.
_FLAKE8_LINE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):\d+: (?P<code>TBX\d+|"
    + "|".join(re.escape(code) for code in FLAKE8_CODES) + r") (?P<msg>.*)$"
)


def pyrules_located_findings(stdout: str, _repo_root: Path) -> list[Finding]:
    """Map selected flake8 codes to rule ids and remove repeated ids from messages."""
    out: list[Finding] = []
    for line in stdout.splitlines():
        if line.lstrip().startswith("{"):
            out.extend(parse_machine_findings(line))
            continue
        m = _FLAKE8_LINE.match(line)
        if m is None:
            continue
        rule = CODE_TO_ID.get(m["code"], m["code"])
        msg = m["msg"]
        if msg.startswith(rule + ": "):
            msg = msg[len(rule) + 2:]
        out.append(
            Finding(
                rule=rule,
                file=m["file"],
                line=int(m["line"]),
                message=msg or None,
            )
        )
    return out


def located_findings(engine_id: str, stdout: str, repo_root: Path) -> list[Finding]:
    """Located findings from one engine's output: erclint from its -json posn,
    javalint from its erclint-shaped JSON (repo-relative keys), pyrules from
    flake8's text, every other engine from its machine NDJSON."""
    if engine_id == "erclint":
        return erclint_located_findings(stdout, repo_root)
    if engine_id == "javalint":
        return javalint_located_findings(stdout, repo_root)
    if engine_id == "pyrules":
        return pyrules_located_findings(stdout, repo_root)
    return parse_machine_findings(stdout)


def _has_ext(path: str, exts: frozenset[str]) -> bool:
    dot = path.rfind(".")
    if dot < 0:
        return False
    return path[dot:] in exts


def _reporters_flag(
    reporters: tuple[tuple[str, str, str], ...],
    exts: frozenset[str],
    transform: Callable[[str], str],
    kind: str = "capture",
    flag: str = "--reporters",
) -> list[str]:
    """Format `<flag>=<path>#<func>,...` for one engine's language and kind.

    Each engine self-filters the shared declaration set. Capture sinks ride
    `--reporters`; usage sinks ride `--usage-sinks` (erclint-only today).
    erclint gets absolute paths (its `file=` load is cwd-independent); the
    syntactic engines get the paths as written.
    """
    picked = [
        f"{transform(f)}#{fn}"
        for f, fn, k in reporters
        if k == kind and _has_ext(f, exts)
    ]
    return [f"{flag}={','.join(picked)}"] if picked else []


def _write_paths_file(paths_dir: Path, paths: list[str]) -> str:
    """One path per line (UTF-8) in a fresh temp file under paths_dir; return its
    absolute path. Engines read the list from here instead of taking thousands of
    positional args, keeping the spawn under ARG_MAX (E2BIG) on large repos."""
    fd, name = tempfile.mkstemp(prefix="paths-", suffix=".txt", dir=str(paths_dir))
    # newline="" pins LF: text mode would write CRLF on Windows, and a trailing
    # `\r` on a path breaks every list-file reader.
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
        for p in paths:
            fh.write(p + "\n")
    return name


def _write_link_targets_file(
    paths_dir: Path, link_targets: tuple[tuple[str, str], ...]
) -> str:
    """The link-target inventory as `<kind>\\t<path>` LF lines in a fresh temp file
    under paths_dir; return its absolute path. Same LF pin as _write_paths_file: a
    trailing `\\r` would break the wrapper's list-file reader."""
    fd, name = tempfile.mkstemp(prefix="linktargets-", suffix=".txt", dir=str(paths_dir))
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
        for kind, path in link_targets:
            fh.write(f"{kind}\t{path}\n")
    return name


def _write_java_argfile(paths_dir: Path, tokens: list[str]) -> str:
    """JDK @argfile of the full launcher invocation (JDK 9+): one double-quoted
    token per line, backslash and double-quote escaped per the launcher's argfile
    grammar. Every token is quoted, not just paths, so a '#' (the argfile comment
    char, e.g. in a --reporters flag) survives. Invoked as `java @<file>`: argfile
    expansion fires only in the launcher-options slot, so the whole `-jar ...`
    invocation rides the file, keeping the spawn under ARG_MAX on large repos."""
    fd, name = tempfile.mkstemp(prefix="javalint-", suffix=".args", dir=str(paths_dir))
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
        for tok in tokens:
            esc = tok.replace("\\", "\\\\").replace('"', '\\"')
            fh.write(f'"{esc}"\n')
    return name


# The three list-file argv shapes, shared by the dev and hermetic registries so
# the two differ only in how they resolve the binary/jar path.


def _paths_from_argv(head: list[str], items: list[str], paths_dir: Path | None) -> list[str]:
    """`head` plus `--paths-from <list-file>` for the go wrapper commands (erclint
    packages, erclint-opengrep / tackbox-jscpd files)."""
    return [*head, "--paths-from", _write_paths_file(paths_dir, items)]


def _node_listfile_argv(
    head: list[str], flag: list[str], files: list[str], paths_dir: Path | None
) -> list[str]:
    """`head` (node + wrapper script) plus the reporters flag and a
    `--files-from <list-file>` for the node wrapper commands."""
    return [*head, *flag, "--files-from", _write_paths_file(paths_dir, files)]


def _java_argfile_argv(
    jar: Path, files: list[str], reporters, paths_dir: Path | None
) -> list[str]:
    """`java @<argfile>` where the argfile carries the whole `-jar ...` invocation
    plus the file list (see _write_java_argfile for why the launcher needs it)."""
    flag = _reporters_flag(reporters, _JAVA_EXTS, lambda f: f)
    return ["java", "@" + _write_java_argfile(paths_dir, ["-jar", str(jar), *flag, *files])]


# The rule id bin/tackbox-eslint.js gives a file ESLint cannot parse.
JS_SYNTAX_ERROR = "tackbox/syntax-error"
# Report these even outside the diff: the parser could not check the file.
SYNTAX_ERRORS = frozenset({JS_SYNTAX_ERROR, CODE_TO_ID["E999"], sources.SHELL_SYNTAX, sources.PWSH_UNCHECKED})

# --- Dev-mode engine specs ------------------------------------------------

_JS_EXTS = frozenset(
    [".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".svelte"]
)
_MD_EXTS = frozenset([".md"])
_GO_EXTS = frozenset([".go"])
_PY_EXTS = frozenset([".py"])
_JAVA_EXTS = frozenset([".java"])
_RUST_EXTS = frozenset([".rs"])
# Extensions matched by any bundled opengrep rule. Go-only now: the sole
# surviving rule is exceptions-go (go-exit-in-recover). Every other language's
# rules handle reporter recognition in their own engine - erclint (Go ERC006,
# by origin), eslint (JS/TS, by origin), pyrules (Python, by declared name) -
# so opengrep no longer scans py/js/ts.
_OPENGREP_EXTS = _GO_EXTS
# Prose duplication is not a defect, so leave Markdown out.
_JSCPD_EXTS = _GO_EXTS | _PY_EXTS | _JAVA_EXTS | _JS_EXTS | _RUST_EXTS
DUPLICATION_ENGINE = "tackbox-jscpd"

_built: set[Path] = set()
_build_locks: dict[Path, threading.Lock] = {}


def _build_once(binary: Path, argv: list[str], cwd: Path) -> Path:
    # Engines start in parallel, and Windows cannot replace a running executable.
    with _build_locks.setdefault(binary, threading.Lock()):
        if binary not in _built:
            subprocess.run(argv, cwd=cwd, check=True)
            _built.add(binary)
    return binary


def _built_go_binary(tackbox_root: Path, name: str) -> Path:
    build_dir = tackbox_root / ".tackbox-dev" / "bin"
    build_dir.mkdir(parents=True, exist_ok=True)
    bin_path = build_dir / name
    return _build_once(bin_path, ["go", "build", "-o", str(bin_path), f"./go/cmd/{name}"], tackbox_root)


def _built_mdlint(tackbox_root: Path) -> Path:
    # rustup finds rust-toolchain.toml from the working directory.
    crate = tackbox_root / "markdown"
    target = crate / "target"
    return _build_once(target / "debug" / exe_name("tackbox-mdlint"),
                       ["cargo", "build", "--quiet", "--locked", "--target-dir", str(target)], crate)


def erclint_exe() -> Path:
    if is_hermetic():
        return _hermetic_erclint_bin("erclint")
    return _built_go_binary(_TACKBOX_PKG_ROOT.parent.parent, "erclint")


def resolve_dev_versions(tackbox_root: Path) -> dict[str, str]:
    def installed(package: str) -> str:
        manifest = tackbox_root / "node_modules" / package / "package.json"
        return json.loads(manifest.read_text(encoding="utf-8"))["version"]

    def locked(crate: str) -> str:
        lock = tomllib.loads((tackbox_root / "markdown" / "Cargo.lock").read_text(encoding="utf-8"))
        return {package["name"]: package["version"] for package in lock["package"]}[crate]

    return {
        "engines": "dev",
        "erclint": "dev",
        "opengrep": _banner_field(lambda: _banner_version("opengrep")),
        "node": _banner_field(lambda: probe_version(Path("node"))),
        "eslint": _banner_field(lambda: installed("eslint")),
        "rumdl": _banner_field(lambda: locked("rumdl")),
    }


def _banner_field(read: Callable[[], str]) -> str:
    try:
        return read()
    except (EnginesStoreError, OSError, ValueError, KeyError, TypeError):
        # no-report: the banner only informs; an engine or doctor reports a broken install
        return "?"


def _banner_version(name: str) -> str:
    """The version of the tool this run resolved, else, resolving and probing
    nothing: `unresolved` under the opt-in, the pin as metadata otherwise."""
    resolved = _tools.get(name)
    if isinstance(resolved, Tool):
        return resolved.version
    if os.environ.get(USE_INSTALLED_ENV) == "1":
        return "unresolved"
    key = store.platform_key()
    pins = load_engines_json()["tools"] if is_hermetic() else _checkout_tools(key) if key else {}
    return pins[name]["version"] if name in pins else "-"


def _erclint_argv(
    repo_root: Path, tackbox_root: Path, pkgs: list[str], reporters=(), paths_dir: Path | None = None
) -> list[str]:
    bin_ = _built_go_binary(tackbox_root, "erclint")
    flag = _reporters_flag(reporters, _GO_EXTS, lambda f: str(repo_root / f))
    usage = _reporters_flag(
        reporters,
        _GO_EXTS,
        lambda f: str(repo_root / f),
        kind="usage",
        flag="--usage-sinks",
    )
    return _paths_from_argv(
        [str(bin_), "-json", *flag, *usage], [f"./{p}" for p in pkgs], paths_dir
    )


def _erclint_opengrep_argv(
    _repo_root: Path, tackbox_root: Path, files: list[str], reporters=(), paths_dir: Path | None = None
) -> list[str]:
    return _opengrep_argv(_built_go_binary(tackbox_root, "erclint-opengrep"), files, paths_dir)


def _opengrep_argv(wrapper: Path, files: list[str], paths_dir: Path) -> list[str]:
    return [*_paths_from_argv([str(wrapper)], files, paths_dir),
            "--opengrep", str(tool("opengrep").path), "--text", str(paths_dir / _CONSOLE_TEXT)]


def _tackbox_jscpd_argv(
    repo_root: Path, tackbox_root: Path, files: list[str], reporters=(), paths_dir: Path | None = None
) -> list[str]:
    bin_ = _built_go_binary(tackbox_root, "tackbox-jscpd")
    return _prepare_jscpd_argv(bin_, tool("jscpd").path, repo_root, files, paths_dir)


def _plain_windows_path(name: str) -> str:
    r"""jscpd 5.4.4 spells every Windows endpoint name in extended-length form
    (`\\?\C:\...`); resolve() keeps the prefix, so the repo-boundary check below
    would reject every endpoint and the callable-zone sidecar would come out
    empty. Off Windows the prefix is an ordinary (if odd) file name."""
    if os.name != "nt":
        return name
    if name.startswith("\\\\?\\UNC\\"):
        return "\\\\" + name[len("\\\\?\\UNC\\"):]
    return name.removeprefix("\\\\?\\")


def _physical_endpoint_path(repo_root: Path, name: str) -> tuple[Path, str] | None:
    path = Path(_plain_windows_path(name))
    if not path.is_absolute():
        path = repo_root / path
    resolved = path.resolve()
    resolved_root = repo_root.resolve()
    if not resolved.is_relative_to(resolved_root):
        return None
    rel = resolved.relative_to(resolved_root)
    if not path.is_file():
        return None
    return path, rel.as_posix()


_ENDPOINT_NAME = re.compile(r'"name"\s*:\s*("(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*")')


def _raw_endpoint_files(repo_root: Path, report: str) -> tuple[bool, list[str]]:
    """Leave validation to the wrapper so it can report malformed output."""
    names = {json.loads(name) for name in _ENDPOINT_NAME.findall(report)}
    physical = (_physical_endpoint_path(repo_root, name) for name in names)
    return bool(names), sorted({path[1] for path in physical if path is not None})


def _write_callable_zones(
    repo_root: Path, files: list[str], path: Path
) -> None:
    document = {"files": {}}
    for rel in files:
        document["files"][rel] = [
            {
                "start": {"line": zone.start.line, "column": zone.start.column},
                "end": {"line": zone.end.line, "column": zone.end.column},
            }
            for zone in callable_zones.zones_for_file(repo_root, rel)
        ]
    path.write_text(
        json.dumps(document, separators=(",", ":"), sort_keys=True),
        encoding="utf-8",
    )


def _run_jscpd(jscpd: Path, repo_root: Path, files: list[str], output: Path, *options: str) -> None:
    absolute = []
    for file in files:
        path = Path(file)
        absolute.append(str(path if path.is_absolute() else (repo_root / path).resolve()))
    config = output / "jscpd.config.json"
    config.write_text(
        json.dumps({"path": absolute}, separators=(",", ":")),
        encoding="utf-8",
    )
    argv = [
        str(jscpd),
        *options,
        "--reporters", "json",
        "--output", str(output),
        "--absolute",
        "--no-gitignore",
        "--no-colors", "--no-tips", "--silent",
        "--config", str(config),
    ]
    try:
        completed = proc.run_bytes(
            argv,
            cwd=repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as e:
        raise EnginesStoreError(f"run jscpd ({jscpd}): {e}") from e
    if completed.returncode != 0:
        detail = proc.decode(completed.stderr).strip()
        raise EnginesStoreError(
            f"run jscpd ({jscpd}) failed ({completed.returncode}): {detail}"
        )


def _prepare_jscpd_argv(
    wrapper: Path,
    jscpd: Path,
    repo_root: Path,
    files: list[str],
    paths_dir: Path | None,
) -> list[str]:
    if paths_dir is None:
        raise ValueError("tackbox-jscpd preparation requires a temporary argv dir")
    _run_jscpd(jscpd, repo_root, files, paths_dir, "--min-tokens", "50", "--min-lines", "5")
    report_path = paths_dir / "jscpd-report.json"
    has_endpoints, endpoint_files = _raw_endpoint_files(repo_root, proc.decode(report_path.read_bytes()))
    head = [str(wrapper), "--report", str(report_path), "--text", str(paths_dir / _CONSOLE_TEXT)]
    if has_endpoints:
        zones_path = paths_dir / "callable-zones.json"
        _write_callable_zones(repo_root, endpoint_files, zones_path)
        head.extend(["--callable-zones", str(zones_path)])
    return _paths_from_argv(head, files, paths_dir)


def _jscpd_coverage_argv(
    repo_root: Path, tackbox_root: Path, files: list[str], _reporters=(), paths_dir: Path | None = None
) -> list[str]:
    # Zero thresholds keep small files in the coverage report.
    _run_jscpd(tool("jscpd").path, repo_root, files, paths_dir, "--complexity",
               "--summary-top", str(len(files)), "--min-tokens", "0", "--min-lines", "0")
    wrapper = (_hermetic_erclint_bin("tackbox-jscpd") if is_hermetic()
               else _built_go_binary(tackbox_root, "tackbox-jscpd"))
    return [str(wrapper), "--coverage", str(paths_dir / "jscpd-complexity.json")]


_JSCPD_COVERAGE = EngineSpec(DUPLICATION_ENGINE, _JSCPD_EXTS, _jscpd_coverage_argv, shared=True)


def jscpd_coverage(repo_root: Path, files: list[str], shared_runs: SharedRuns | None) -> EngineResult:
    """jscpd can skip files and still exit 0."""
    [result] = run_engines([(_JSCPD_COVERAGE, files)], repo_root, _TACKBOX_PKG_ROOT.parent.parent,
                           machine=True, shared_runs=shared_runs)
    return result


def _javalint_src_hash(tackbox_root: Path) -> str:
    """Digest of the java sources + pom that determine the shaded jar. Keys the
    dev-jar cache slot and (via cache._DEV_PAYLOAD) invalidates consumer content
    caches when a java rule changes."""
    h = hashlib.sha256()
    h.update(b"javalint-src-v1\n")
    src = tackbox_root / "java" / "src" / "main"
    if src.is_dir():
        h.update(sha256_tree(src).encode())
    h.update(b"\t")
    pom = tackbox_root / "java" / "pom.xml"
    if pom.is_file():
        h.update(sha256_file(pom).encode())
    return h.hexdigest()


def _built_javalint_jar(tackbox_root: Path) -> Path:
    """Build the shaded javalint.jar with maven, cached by java-source hash in
    .tackbox-dev. Unlike the go dev binaries (rebuilt each run, fast via go's
    own cache), `mvn package` has no cheap no-op, so a source change alone
    triggers a rebuild; the jar is the same one build_wheels.py packs into thin."""
    build_dir = tackbox_root / ".tackbox-dev"
    build_dir.mkdir(parents=True, exist_ok=True)
    jar = build_dir / f"javalint-{_javalint_src_hash(tackbox_root)}.jar"
    if jar.is_file():
        return jar
    mvn = shutil.which("mvn") or "mvn"
    subprocess.run(
        [mvn, "-q", "-B", "-f", str(tackbox_root / "java" / "pom.xml"),
         "-DskipTests", "package"],
        cwd=tackbox_root,
        check=True,
    )
    built = tackbox_root / "java" / "target" / "javalint.jar"
    if not built.is_file():
        raise FileNotFoundError(f"expected shaded jar at {built} after mvn package")
    # Publish into the hash-named slot atomically so a concurrent lint never
    # reads a half-copied jar.
    tmp = build_dir / f".javalint-{os.getpid()}.jar.tmp"
    shutil.copyfile(built, tmp)
    os.replace(tmp, jar)
    return jar


def _javalint_argv(
    _repo_root: Path, tackbox_root: Path, files: list[str], reporters=(), paths_dir: Path | None = None
) -> list[str]:
    jar = _built_javalint_jar(tackbox_root)
    return _java_argfile_argv(jar, files, reporters, paths_dir)


def _tackbox_eslint_argv(
    _repo_root: Path, tackbox_root: Path, files: list[str], reporters=(), paths_dir: Path | None = None
) -> list[str]:
    flag = _reporters_flag(reporters, _JS_EXTS, lambda f: f)
    head = ["node", str(tackbox_root / "bin" / "tackbox-eslint.js")]
    return _node_listfile_argv(head, flag, files, paths_dir)


def _tackbox_mdlint_argv(
    _repo_root: Path, tackbox_root: Path, files: list[str], _reporters=(), paths_dir: Path | None = None
) -> list[str]:
    return [str(_built_mdlint(tackbox_root)), "--files-from", _write_paths_file(paths_dir, files)]


def _pyrules_argv(
    _repo_root: Path, _tackbox_root: Path, files: list[str], reporters=(), paths_dir: Path | None = None
) -> list[str]:
    """Build the flake8 invocation shared by dev and hermetic engines.

    A file list avoids ARG_MAX; the current interpreter provides flake8
    and the TBX plugin in the same environment.
    """
    flag = _reporters_flag(reporters, _PY_EXTS, lambda f: f)
    listfile = _write_paths_file(paths_dir, files)
    return [
        sys.executable,
        # `-m` on a submodule its package already imports emits a benign runpy
        # RuntimeWarning ("found in sys.modules ... prior to execution"); silence
        # just that class so it never leaks onto the engine stderr the CLI surfaces.
        "-W", "ignore::RuntimeWarning:runpy",
        "-m", "tackbox.pyrules.checker",
        "--files-from", listfile,
        "--isolated", "--disable-noqa", "--select=" + ",".join(("TBX", *FLAKE8_CODES)),
        *flag,
    ]


def _rustlint_argv(
    _repo_root: Path, _tackbox_root: Path, files: list[str], reporters=(), paths_dir: Path | None = None
) -> list[str]:
    return [sys.executable, "-I", "-m", "tackbox.rustlint", "--files-from", _write_paths_file(paths_dir, files)]


_RUSTLINT = EngineSpec(
    id="rustlint", extensions=_RUST_EXTS, build_argv=_rustlint_argv,
    machine_flag=True, tools=("ast-grep",),
)


def _pslint_argv(
    _repo_root: Path, _tackbox_root: Path, files: list[str], _reporters=(), paths_dir: Path | None = None
) -> list[str]:
    return [sys.executable, "-I", "-m", "tackbox.pslint", "--files-from", _write_paths_file(paths_dir, files)]


_PSLINT = EngineSpec(
    id="pslint", extensions=frozenset(), languages=frozenset({sources.POWERSHELL}),
    build_argv=_pslint_argv, machine_flag=True, tools=("tree-sitter-pwsh",),
)


def _shelllint_argv(
    repo_root: Path, _tackbox_root: Path, files: list[str], _reporters=(), paths_dir: Path | None = None
) -> list[str]:
    return shelllint.lint_argv(erclint_exe(), repo_root, files, paths_dir)


_SHELLLINT = EngineSpec(
    id="shelllint", extensions=frozenset(), languages=frozenset({sources.BASH, sources.POSIX}),
    build_argv=_shelllint_argv, machine_flag=True,
)


def _drop_go_testdata(path: str) -> bool:
    """Go convention: `testdata/` at any level is not part of any package."""
    if path.endswith(".go") and "testdata" in path.split("/")[:-1]:
        return False
    return True


DEV_ENGINES: list[EngineSpec] = [
    EngineSpec(
        id="erclint",
        extensions=_GO_EXTS,
        build_argv=_erclint_argv,
        package_mode=True,
        path_filter=_drop_go_testdata,
        machine_flag=True,
    ),
    EngineSpec(
        id="erclint-opengrep",
        extensions=_OPENGREP_EXTS,
        build_argv=_erclint_opengrep_argv,
        path_filter=_drop_go_testdata,
        machine_flag=True,
        judges_markers=False,
        tools=("opengrep",),
        shared=True,
    ),
    EngineSpec(
        id=DUPLICATION_ENGINE,
        extensions=_JSCPD_EXTS,
        build_argv=_tackbox_jscpd_argv,
        path_filter=_drop_go_testdata,
        machine_flag=True,
        cacheable=False,
        tools=("jscpd",),
        shared=True,
    ),
    EngineSpec(
        id="javalint",
        extensions=_JAVA_EXTS,
        build_argv=_javalint_argv,
        machine_flag=True,
    ),
    EngineSpec(
        id="tackbox-eslint",
        extensions=_JS_EXTS,
        build_argv=_tackbox_eslint_argv,
        machine_flag=True,
    ),
    EngineSpec(
        id="tackbox-mdlint",
        extensions=_MD_EXTS,
        build_argv=_tackbox_mdlint_argv,
        machine_flag=True,
        # Cross-file link rule: a per-file digest cannot express the dependency on
        # target .md content and inventory composition, so it always re-runs (the
        # jscpd precedent); a warm cache never hides a target renamed out from
        # under a link.
        cacheable=False,
        wants_link_targets=True,
        own_cache=True,
    ),
    EngineSpec(
        id="pyrules",
        extensions=_PY_EXTS,
        build_argv=_pyrules_argv,
        machine_flag=True,
    ),
    _RUSTLINT,
    _PSLINT,
    _SHELLLINT,
]


# --- Hermetic-mode engine specs -------------------------------------------


def _hermetic_erclint_bin(name: str) -> Path:
    return _TACKBOX_PKG_ROOT / "bin" / exe_name(name)


def _hermetic_rule_script(name: str) -> Path:
    return _TACKBOX_PKG_ROOT / "rules" / "bin" / name


def _erclint_argv_hermetic(
    repo_root: Path, _tackbox_root: Path, pkgs: list[str], reporters=(), paths_dir: Path | None = None
) -> list[str]:
    flag = _reporters_flag(reporters, _GO_EXTS, lambda f: str(repo_root / f))
    usage = _reporters_flag(
        reporters,
        _GO_EXTS,
        lambda f: str(repo_root / f),
        kind="usage",
        flag="--usage-sinks",
    )
    head = [str(_hermetic_erclint_bin("erclint")), "-json", *flag, *usage]
    return _paths_from_argv(head, [f"./{p}" for p in pkgs], paths_dir)


def _erclint_opengrep_argv_hermetic(
    _repo_root: Path, _tackbox_root: Path, files: list[str], reporters=(), paths_dir: Path | None = None
) -> list[str]:
    return _opengrep_argv(_hermetic_erclint_bin("erclint-opengrep"), files, paths_dir)


def _tackbox_jscpd_argv_hermetic(
    repo_root: Path, _tackbox_root: Path, files: list[str], reporters=(), paths_dir: Path | None = None
) -> list[str]:
    """Run jscpd once, then invoke the thin-wheel post-processor."""
    return _prepare_jscpd_argv(
        _hermetic_erclint_bin("tackbox-jscpd"),
        tool("jscpd").path,
        repo_root,
        files,
        paths_dir,
    )


def _javalint_argv_hermetic(
    _repo_root: Path, _tackbox_root: Path, files: list[str], reporters=(), paths_dir: Path | None = None
) -> list[str]:
    """`java` is the system toolchain (like go), not a bundled binary; the jar
    rides in the thin wheel. doctor's java-toolchain check gates its presence
    and version."""
    jar = _TACKBOX_PKG_ROOT / "bin" / "javalint.jar"
    return _java_argfile_argv(jar, files, reporters, paths_dir)


def _tackbox_eslint_argv_hermetic(
    _repo_root: Path, _tackbox_root: Path, files: list[str], reporters=(), paths_dir: Path | None = None
) -> list[str]:
    flag = _reporters_flag(reporters, _JS_EXTS, lambda f: f)
    head = [str(tool("node").path), str(_hermetic_rule_script("tackbox-eslint.js"))]
    return _node_listfile_argv(head, flag, files, paths_dir)


def _tackbox_mdlint_argv_hermetic(
    _repo_root: Path, _tackbox_root: Path, files: list[str], _reporters=(), paths_dir: Path | None = None
) -> list[str]:
    return [str(_hermetic_erclint_bin("tackbox-mdlint")), "--files-from", _write_paths_file(paths_dir, files)]


HERMETIC_ENGINES: list[EngineSpec] = [
    EngineSpec(
        id="erclint",
        extensions=_GO_EXTS,
        build_argv=_erclint_argv_hermetic,
        package_mode=True,
        path_filter=_drop_go_testdata,
        machine_flag=True,
    ),
    EngineSpec(
        id="erclint-opengrep",
        extensions=_OPENGREP_EXTS,
        build_argv=_erclint_opengrep_argv_hermetic,
        path_filter=_drop_go_testdata,
        machine_flag=True,
        judges_markers=False,
        tools=("opengrep",),
        shared=True,
    ),
    EngineSpec(
        id=DUPLICATION_ENGINE,
        extensions=_JSCPD_EXTS,
        build_argv=_tackbox_jscpd_argv_hermetic,
        path_filter=_drop_go_testdata,
        machine_flag=True,
        cacheable=False,
        tools=("jscpd",),
        shared=True,
    ),
    EngineSpec(
        id="javalint",
        extensions=_JAVA_EXTS,
        build_argv=_javalint_argv_hermetic,
        machine_flag=True,
    ),
    EngineSpec(
        id="tackbox-eslint",
        extensions=_JS_EXTS,
        build_argv=_tackbox_eslint_argv_hermetic,
        machine_flag=True,
        tools=("node", "npm-packages"),
    ),
    EngineSpec(
        id="tackbox-mdlint",
        extensions=_MD_EXTS,
        build_argv=_tackbox_mdlint_argv_hermetic,
        machine_flag=True,
        cacheable=False,
        wants_link_targets=True,
        own_cache=True,
    ),
    EngineSpec(
        id="pyrules",
        extensions=_PY_EXTS,
        build_argv=_pyrules_argv,
        machine_flag=True,
    ),
    _RUSTLINT,
    _PSLINT,
    _SHELLLINT,
]


def active_engines() -> list[EngineSpec]:
    return HERMETIC_ENGINES if is_hermetic() else DEV_ENGINES


def load_engines_json() -> dict:
    path = _TACKBOX_PKG_ROOT / "engines.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise EnginesStoreError(f"cannot read {path}: {error}; reinstall tackbox") from error


def resolve_hermetic_versions() -> dict[str, str]:
    lock_dir = _TACKBOX_PKG_ROOT / "vendor"

    def packed(engine_id: str) -> str:
        return {e["id"]: e for e in load_engines_json()["engines"]}[engine_id]["version"]

    return {
        "engines": _banner_field(lambda: f"sha256:{engines_hash_hermetic()}"),
        "erclint": _banner_field(lambda: packed("erclint")),
        "opengrep": _banner_field(lambda: _banner_version("opengrep")),
        "node": _banner_field(lambda: _banner_version("node")),
        "eslint": _banner_field(lambda: _lock_version(lock_dir, "eslint")),
        "rumdl": _banner_field(lambda: packed("rust-dependency/rumdl")),
    }


def engines_hash_hermetic() -> str:
    return load_engines_json().get("payload_sha256", "?")
